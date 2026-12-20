"""Tests for v1.3 topology presets and starter rollover hook templates."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
import tempfile
import tomllib
import unittest
from unittest.mock import patch

from ocx.profile_manager import (
    HARDCODED_HOME_PATH_RE,
    ProfileError,
    ProfileSafetyError,
    init_profile,
    validate_profile_dir,
)
from ocx.topology_presets import (
    VALID_TOPOLOGY_PRESETS,
    VALID_TOPOLOGY_RUNTIMES,
    list_topology_presets,
    render_preset_files,
    render_starter_rollover_hooks,
    render_topology_toml,
    render_worktree_toml,
)
from ocx.rollover import evaluate_rollover_stop
from ocx.universal_hook import handle_universal_hook
from ocx.worktree_provisioner import config_from_mapping

PROFILE_TOML = """[workspace]
root = "${HOME}/workspace"

[runtime]
default = "claude"

[hygiene]
enabled = true

[adoption]
manage_claude_md = false
manage_agents_md = false
manage_gemini_md = false
"""

COMBOS = [(p, r) for p in VALID_TOPOLOGY_PRESETS for r in VALID_TOPOLOGY_RUNTIMES]


def _make_profile(root: Path) -> Path:
    profile = root / "profile"
    profile.mkdir()
    (profile / "profile.toml").write_text(PROFILE_TOML, encoding="utf-8")
    return profile


class TopologyRenderTests(unittest.TestCase):
    def test_list_presets_metadata(self) -> None:
        items = list_topology_presets()
        self.assertEqual([i["name"] for i in items], list(VALID_TOPOLOGY_PRESETS))
        by = {i["name"]: i for i in items}
        self.assertEqual((by["solo"]["planners"], by["solo"]["max_executors"]), (1, 2))
        self.assertEqual((by["team"]["planners"], by["team"]["max_executors"]), (2, 4))
        self.assertEqual((by["fleet"]["planners"], by["fleet"]["max_executors"]), (4, 8))
        self.assertEqual(by["solo"]["default_runtime"], "tmux")
        self.assertEqual(by["team"]["default_runtime"], "tmux")
        self.assertEqual(by["fleet"]["default_runtime"], "herdr")
        self.assertEqual(by["fleet"]["summary"],
                         "Coordinator (master planner), four planners, and a large self-healing executor pool.")
        for item in items:
            self.assertEqual(item["supported_runtimes"], list(VALID_TOPOLOGY_RUNTIMES))
            for key in ("summary", "review_mode", "features"):
                self.assertTrue(item[key])

    def test_all_combinations_valid_toml_and_portable(self) -> None:
        for preset, runtime in COMBOS:
            with self.subTest(preset=preset, runtime=runtime):
                files = render_preset_files(preset, runtime=runtime)
                self.assertEqual(
                    sorted(files),
                    ["hooks/claude-rollover-hooks.json", "topology.toml", "worktree.toml"],
                )
                for rel, content in files.items():
                    self.assertIsNone(HARDCODED_HOME_PATH_RE.search(content), rel)
                    if rel.endswith(".toml"):
                        tomllib.loads(content)
                    else:
                        json.loads(content)
                topo = tomllib.loads(files["topology.toml"])
                for section in ("topology", "runtime", "pool", "review", "loop"):
                    self.assertIn(section, topo)
                self.assertEqual(topo["runtime"]["kind"], runtime)
                expected = {"tmux": "tmux", "herdr": "pool", "headless": "subprocess"}[runtime]
                self.assertEqual(topo["runtime"]["backend"], expected)
                # worktree.toml must be accepted by the real provisioner schema.
                config_from_mapping(tomllib.loads(files["worktree.toml"]))

    def test_preset_settings_are_distinct(self) -> None:
        solo = tomllib.loads(render_topology_toml("solo"))
        team = tomllib.loads(render_topology_toml("team"))
        fleet = tomllib.loads(render_topology_toml("fleet"))
        self.assertEqual((solo["topology"]["planners"], solo["topology"]["max_executors"]), (1, 2))
        self.assertEqual((team["topology"]["planners"], team["topology"]["max_executors"]), (2, 4))
        self.assertEqual((fleet["topology"]["planners"], fleet["topology"]["max_executors"]), (4, 8))
        for cfg in (solo, team, fleet):
            self.assertEqual(cfg["topology"]["default_tier"], 2)
            self.assertTrue(cfg["loop"]["verify_slot"])
        self.assertFalse(solo["review"]["enforce_opposite_vendor"])
        self.assertTrue(team["review"]["enforce_opposite_vendor"])
        self.assertTrue(team["review"]["parallel_review"])
        self.assertTrue(team["pool"]["protect_pool_panes"])
        self.assertTrue(fleet["topology"]["master_planner_mod"])
        self.assertTrue(fleet["pool"]["auto_reclaim_pool"])
        self.assertEqual(fleet["pool"]["watchdog_sec"], 90)
        self.assertTrue(fleet["pool"]["quota_failover"])
        self.assertFalse(team["pool"]["auto_reclaim_pool"])
        self.assertEqual(len({solo["loop"]["token_budget"], team["loop"]["token_budget"], fleet["loop"]["token_budget"]}), 3)

    def test_default_runtime_per_preset(self) -> None:
        self.assertEqual(tomllib.loads(render_topology_toml("solo"))["runtime"]["kind"], "tmux")
        self.assertEqual(tomllib.loads(render_topology_toml("team"))["runtime"]["kind"], "tmux")
        self.assertEqual(tomllib.loads(render_topology_toml("fleet"))["runtime"]["kind"], "herdr")

    def test_worktree_toml_shared_cache_only_team_fleet(self) -> None:
        flags = {p: tomllib.loads(render_worktree_toml(p))["shared_uv_cache"] for p in VALID_TOPOLOGY_PRESETS}
        self.assertEqual(flags, {"solo": False, "team": True, "fleet": True})

    def test_invalid_values_raise(self) -> None:
        with self.assertRaises(ValueError):
            render_topology_toml("huge")
        with self.assertRaises(ValueError):
            render_topology_toml("solo", runtime="docker")
        with self.assertRaises(ValueError):
            render_worktree_toml("huge")
        with self.assertRaises(ValueError):
            render_preset_files("team", runtime="nope")

    def test_hooks_without_rollover_files(self) -> None:
        files = render_preset_files("solo", include_rollover_hooks=False)
        self.assertEqual(sorted(files), ["topology.toml", "worktree.toml"])


class RolloverHookTests(unittest.TestCase):
    def test_hooks_structure_and_portability(self) -> None:
        data = render_starter_rollover_hooks()
        text = json.dumps(data)
        self.assertEqual(json.loads(text), data)
        self.assertEqual(
            set(data["hooks"]),
            {"SessionStart", "SubagentStart", "SubagentStop", "PreCompact", "Stop"},
        )
        self.assertIsNone(HARDCODED_HOME_PATH_RE.search(text))
        for entries in data["hooks"].values():
            command = entries[0]["hooks"][0]["command"]
            self.assertTrue(command.startswith("pitloop hook --event "), command)
        self.assertIn("--threshold 50", data["hooks"]["Stop"][0]["hooks"][0]["command"])

    def test_custom_bin_and_threshold(self) -> None:
        data = render_starter_rollover_hooks(pitloop_bin="ocx", threshold_pct=60)
        stop = data["hooks"]["Stop"][0]["hooks"][0]["command"]
        self.assertTrue(stop.startswith("ocx hook"))
        self.assertIn("--threshold 60", stop)

    def test_threshold_bounds(self) -> None:
        for bad in (9, 96, 0, -1, 1000, True, "50"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                render_starter_rollover_hooks(threshold_pct=bad)  # type: ignore[arg-type]
        render_starter_rollover_hooks(threshold_pct=10)
        render_starter_rollover_hooks(threshold_pct=95)

    def test_hard_cap_never_below_threshold(self) -> None:
        for threshold in (10, 48, 50, 75, 76, 90, 95):
            with self.subTest(threshold=threshold):
                data = render_starter_rollover_hooks(threshold_pct=threshold)
                for event in ("Stop", "SubagentStop", "PreCompact"):
                    tokens = shlex.split(data["hooks"][event][0]["hooks"][0]["command"])
                    got_threshold = int(tokens[tokens.index("--threshold") + 1])
                    got_cap = int(tokens[tokens.index("--hard-cap") + 1])
                    self.assertEqual(got_threshold, threshold)
                    self.assertGreaterEqual(got_cap, threshold)
                    self.assertGreaterEqual(got_cap, 75)

    def test_threshold_90_runs_through_rollover_evaluator(self) -> None:
        data = render_starter_rollover_hooks(threshold_pct=90)
        tokens = shlex.split(data["hooks"]["Stop"][0]["hooks"][0]["command"])
        self.assertEqual(tokens[tokens.index("--threshold") + 1], "90")
        self.assertEqual(tokens[tokens.index("--hard-cap") + 1], "90")
        with tempfile.TemporaryDirectory() as tmp:
            decision = evaluate_rollover_stop(
                "session-90",
                context_pct=50,
                threshold_pct=int(tokens[tokens.index("--threshold") + 1]),
                hard_cap_pct=int(tokens[tokens.index("--hard-cap") + 1]),
                state_dir=Path(tmp),
            )
            self.assertIsNotNone(decision)

    def test_precompact_uses_stop_event_never_pre_invocation(self) -> None:
        for threshold in (50, 90):
            with self.subTest(threshold=threshold):
                data = render_starter_rollover_hooks(threshold_pct=threshold)
                command = data["hooks"]["PreCompact"][0]["hooks"][0]["command"]
                tokens = shlex.split(command)
                self.assertEqual(tokens[tokens.index("--event") + 1], "stop")
                self.assertNotIn("pre-invocation", command)
                self.assertEqual(tokens[tokens.index("--threshold") + 1], str(threshold))
                self.assertEqual(tokens[tokens.index("--hard-cap") + 1], str(max(75, threshold)))
        for event, entries in render_starter_rollover_hooks()["hooks"].items():
            if event != "SessionStart":
                self.assertNotIn("pre-invocation", entries[0]["hooks"][0]["command"], event)

    def test_precompact_command_reaches_rollover_evaluation_via_universal_hook(self) -> None:
        data = render_starter_rollover_hooks(threshold_pct=90)
        tokens = shlex.split(data["hooks"]["PreCompact"][0]["hooks"][0]["command"])
        event = tokens[tokens.index("--event") + 1]
        threshold = int(tokens[tokens.index("--threshold") + 1])
        hard_cap = int(tokens[tokens.index("--hard-cap") + 1])
        payload = {"session_id": "precompact-session"}
        with tempfile.TemporaryDirectory() as tmp:
            options = dict(
                env={}, state_dir=Path(tmp), threshold_pct=threshold, hard_cap_pct=hard_cap,
                spawn_clear=False, now_epoch=100.0,
            )
            with patch("ocx.harness_hooks.handle_rollover_event", return_value={"native": True}) as rollover:
                result = handle_universal_hook(event, payload, harness="claude", **options)
            self.assertEqual(result, ("claude", {"native": True}))
            rollover.assert_called_once()
            self.assertEqual(rollover.call_args.args[1], "stop")
            self.assertEqual(rollover.call_args.kwargs["threshold_pct"], 90)
            self.assertEqual(rollover.call_args.kwargs["hard_cap_pct"], 90)
            # Unpatched path must also complete (fail-open) and the evaluator accepts the values.
            handle_universal_hook(event, payload, harness="claude", **options)
            evaluate_rollover_stop(
                "precompact-session", context_pct=50, threshold_pct=threshold,
                hard_cap_pct=hard_cap, state_dir=Path(tmp),
            )

    def test_hook_events_are_valid_cli_events(self) -> None:
        valid = {"pre-tool", "stop", "session-start", "pre-invocation", "subagent-start", "subagent-stop", "session-end", "notification"}
        data = render_starter_rollover_hooks()
        for entries in data["hooks"].values():
            command = entries[0]["hooks"][0]["command"]
            event = re.search(r"--event (\S+)", command).group(1)  # type: ignore[union-attr]
            self.assertIn(event, valid)


class InitProfilePresetTests(unittest.TestCase):
    def test_force_reports_only_different_source_files_as_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile, home = root / "profile", root / "home"
            init_profile(profile, home_dir=home, preset="solo", apply=True)
            preview = init_profile(profile, home_dir=home, preset="solo", force=True)
            self.assertTrue(all(item["action"] == "unchanged" for item in preview["source_actions"]))
            topology = profile / "topology.toml"
            original = topology.read_text()
            topology.write_text(original + "\n# User change\n")
            preview = init_profile(profile, home_dir=home, preset="solo", force=True)
            self.assertEqual({item["file"]: item["action"] for item in preview["source_actions"]}, {
                "profile.toml": "unchanged", "topology.toml": "update",
                "worktree.toml": "unchanged", "hooks/claude-rollover-hooks.json": "unchanged",
            })
            self.assertIn("# User change", topology.read_text())
            applied = init_profile(profile, home_dir=home, preset="solo", force=True, apply=True)
            self.assertEqual(applied["source_actions"], preview["source_actions"])
            self.assertEqual(topology.read_text(), original)

    def test_absent_directory_bootstraps_every_preset_without_preview_writes(self) -> None:
        for preset in VALID_TOPOLOGY_PRESETS:
            with self.subTest(preset=preset), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                profile, home = root / "nested" / "profile", root / "home"
                dry = init_profile(profile, home_dir=home, preset=preset)
                self.assertTrue(dry["validation"]["valid"])
                self.assertEqual(len(dry["template_only"]), 3)
                self.assertEqual(dry["runtime_files"], [])
                self.assertFalse(profile.exists())
                self.assertFalse(home.exists())
                applied = init_profile(profile, home_dir=home, preset=preset, apply=True)
                self.assertTrue(applied["validation"]["valid"])
                data = tomllib.loads((profile / "profile.toml").read_text())
                self.assertEqual(data["profile"]["name"], preset)
                self.assertIn("adoption", data)

    def test_missing_profile_without_preset_provides_next_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "new profile"
            for exists in (False, True):
                if exists:
                    profile.mkdir()
                with self.assertRaisesRegex(ProfileError, r"Run: pitloop profile init .* --preset solo --apply"):
                    init_profile(profile, home_dir=Path(tmp) / "home", apply=True)

    def test_every_combination_validates_and_applies(self) -> None:
        for preset, runtime in COMBOS:
            with self.subTest(preset=preset, runtime=runtime), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                profile = _make_profile(root)
                home = root / "home"
                home.mkdir()
                result = init_profile(profile, home_dir=home, apply=True, preset=preset, runtime=runtime)
                self.assertEqual(result["preset"], preset)
                self.assertEqual(result["runtime"], runtime)
                self.assertTrue((profile / "topology.toml").is_file())
                self.assertTrue((profile / "worktree.toml").is_file())
                self.assertTrue((profile / "hooks" / "claude-rollover-hooks.json").is_file())
                report = validate_profile_dir(profile, home_dir=home)
                self.assertTrue(report["valid"], report["errors"])
                self.assertIn("topology.toml", report["optional_configs"])

    def test_default_runtime_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            result = init_profile(profile, home_dir=root / "home", preset="fleet")
            self.assertEqual(result["runtime"], "herdr")

    def test_include_rollover_hooks_false(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            init_profile(profile, home_dir=root / "home", apply=True, preset="team", include_rollover_hooks=False)
            self.assertFalse((profile / "hooks").exists())

    def test_dry_run_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            result = init_profile(profile, home_dir=root / "home", preset="solo")
            self.assertTrue(result["dry_run"])
            self.assertFalse((profile / "topology.toml").exists())

    def test_invalid_preset_or_runtime_fails_before_any_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "never-created"
            home = root / "home"
            with self.assertRaises(ProfileError):
                init_profile(missing, home_dir=home, apply=True, preset="giant")
            with self.assertRaises(ProfileError):
                init_profile(missing, home_dir=home, apply=True, preset="solo", runtime="docker")
            self.assertFalse(missing.exists())
            self.assertFalse(home.exists())
            profile = _make_profile(root)
            with self.assertRaises(ProfileError):
                init_profile(profile, home_dir=home, apply=True, preset="team", runtime="bogus")
            self.assertEqual([p.name for p in profile.iterdir()], ["profile.toml"])
            self.assertFalse(home.exists())

    def test_runtime_without_preset_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            with self.assertRaises(ProfileError):
                init_profile(profile, home_dir=root / "home", runtime="tmux")

    def test_existing_different_file_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            (profile / "topology.toml").write_text("# mine\n", encoding="utf-8")
            with self.assertRaises(ProfileError):
                init_profile(profile, home_dir=root / "home", apply=True, preset="solo")
            self.assertEqual((profile / "topology.toml").read_text(encoding="utf-8"), "# mine\n")
            self.assertFalse((profile / "worktree.toml").exists())

    def test_rerun_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            home = root / "home"
            init_profile(profile, home_dir=home, apply=True, preset="team", runtime="headless")
            init_profile(profile, home_dir=home, apply=True, preset="team", runtime="headless")

    def test_invalid_profile_is_not_mutated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = root / "profile"
            profile.mkdir()
            invalid = "[workspace]\nroot = 123\n"
            (profile / "profile.toml").write_text(invalid)
            with self.assertRaises(ProfileError):
                init_profile(profile, home_dir=root / "home", apply=True, preset="solo")
            self.assertEqual(list(profile.iterdir()), [profile / "profile.toml"])
            self.assertEqual((profile / "profile.toml").read_text(), invalid)

    def test_legacy_call_keeps_exact_output_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            dry = init_profile(profile, home_dir=root / "home")
            self.assertNotIn("preset", dry)
            applied = init_profile(profile, home_dir=root / "home", apply=True)
            self.assertNotIn("preset", applied)
            self.assertEqual([p.name for p in profile.iterdir()], ["profile.toml"])

    def test_symlinked_hooks_dir_is_refused_and_nothing_escapes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            outside = root / "outside"
            outside.mkdir()
            os.symlink(outside, profile / "hooks")
            home = root / "home"
            with self.assertRaises(ProfileSafetyError):
                init_profile(profile, home_dir=home, apply=True, preset="team")
            self.assertEqual(list(outside.iterdir()), [])
            self.assertFalse((profile / "topology.toml").exists())
            self.assertFalse(home.exists())

    def test_symlinked_preset_file_is_refused(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            outside = root / "outside.toml"
            outside.write_text("# keep\n", encoding="utf-8")
            os.symlink(outside, profile / "topology.toml")
            with self.assertRaises(ProfileSafetyError):
                init_profile(profile, home_dir=root / "home", apply=True, preset="solo")
            self.assertEqual(outside.read_text(encoding="utf-8"), "# keep\n")
            self.assertFalse((profile / "worktree.toml").exists())

    def test_symlink_refused_on_dry_run_too(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            outside = root / "outside"
            outside.mkdir()
            os.symlink(outside, profile / "hooks")
            with self.assertRaises(ProfileSafetyError):
                init_profile(profile, home_dir=root / "home", preset="fleet")

    def test_validate_flags_symlinked_hooks_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            outside = root / "outside"
            outside.mkdir()
            (outside / "claude-rollover-hooks.json").write_text('{"hooks": {}}', encoding="utf-8")
            os.symlink(outside, profile / "hooks")
            report = validate_profile_dir(profile, home_dir=root)
            self.assertFalse(report["valid"])
            self.assertTrue(any("symlinked path component" in e for e in report["errors"]))

    def test_validate_rejects_bad_hooks_json_and_home_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile = _make_profile(root)
            hooks = profile / "hooks"
            hooks.mkdir()
            (hooks / "claude-rollover-hooks.json").write_text("{not json", encoding="utf-8")
            report = validate_profile_dir(profile, home_dir=root)
            self.assertFalse(report["valid"])
            self.assertTrue(any("claude-rollover-hooks.json" in e for e in report["errors"]))
            bad = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "/home/someone/bin/x"}]}]}}
            (hooks / "claude-rollover-hooks.json").write_text(json.dumps(bad), encoding="utf-8")
            report = validate_profile_dir(profile, home_dir=root)
            self.assertFalse(report["valid"])
            self.assertTrue(any("Hardcoded host path" in e for e in report["errors"]))


if __name__ == "__main__":
    unittest.main()
