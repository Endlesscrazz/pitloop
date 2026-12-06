"""Configuration validation, partial merges, and atomic persistence."""

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ocx.config import default_config_path, load_config, resolve_project_defaults, save_config, save_default_config
from ocx.schema import BudgetSpec, ContainerSpec, OcxConfig


class ConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ocx-config-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "config.json"

    def write_config(self, payload):
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_default_path_and_environment_override(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "home", return_value=self.root):
            self.assertEqual(default_config_path(), self.root / ".config/ocx/config.json")
        with patch.dict(os.environ, {"OCX_CONFIG_PATH": str(self.path)}):
            self.assertEqual(default_config_path(), self.path)
            self.assertEqual(save_config(OcxConfig()), self.path)
            self.assertEqual(load_config(), OcxConfig())

    def test_missing_file_returns_independent_defaults(self):
        first = load_config(self.path)
        first.projects["repo-alpha"] = {"tier": 1}
        self.assertEqual(load_config(self.path), OcxConfig())
        self.assertFalse(self.path.exists())

    def test_partial_sections_merge_over_defaults(self):
        self.write_config({"ui": {"fresh_hours": 48}, "shunt": {"enabled": False},
                           "defaults": {"tier": 3}, "projects": {"repo-alpha": {"model": "worker-model"}}})
        config = load_config(self.path)
        self.assertEqual(config.fresh_hours, 48)
        self.assertEqual(config.max_card_rows, 5)
        self.assertEqual(config.shunt_min_lines, 400)
        self.assertFalse(config.shunt_enabled)
        self.assertEqual(config.default_tier, 3)
        self.assertEqual(config.default_executor, "claude")
        self.assertEqual(config.projects, {"repo-alpha": {"model": "worker-model"}})

    def test_phase4_configuration_keeps_container_and_disabled_budget_defaults(self):
        for payload in ({}, {"ui": {"fresh_hours": 48}, "projects": {}}):
            with self.subTest(payload=payload):
                self.write_config(payload)
                config = load_config(self.path)
                self.assertEqual(config.container, ContainerSpec())
                self.assertEqual(config.container.memory, "2g")
                self.assertEqual(config.budgets, BudgetSpec())
                self.assertIs(config.budgets.enabled, False)
        self.path.unlink()
        self.assertIs(load_config(self.path).budgets.enabled, False)

    def test_container_and_budget_partial_overrides_and_roundtrip(self):
        self.write_config({"container": {"memory": "512m", "cpus": "0.5"},
                           "budgets": {"max_cost_usd": 20}})
        config = load_config(self.path)
        self.assertEqual(config.container, replace(ContainerSpec(), memory="512m", cpus="0.5"))
        self.assertEqual(config.budgets, replace(BudgetSpec(), max_cost_usd=20.0))
        self.assertIs(type(config.budgets.max_cost_usd), float)
        self.assertFalse(config.budgets.enabled)
        save_config(config, self.path)
        self.assertEqual(load_config(self.path), config)

    def test_container_and_budget_valid_boundaries(self):
        for memory in ("6m", "2g", "512m", "6291456", "6291456b", "6144k", "6291456B", "6144K", "6M", "2G"):
            for network in ("none", "bridge", "host", "task-network"):
                with self.subTest(memory=memory, network=network):
                    self.write_config({"container": {"image": "worker:latest", "memory": memory,
                                       "cpus": "0.5", "pids_limit": 16, "lease_seconds": 60,
                                       "network": network}, "budgets": {"enabled": True,
                                       "max_total_tokens": 1000, "max_cost_usd": 0.01}})
                    config = load_config(self.path)
                    self.assertTrue(config.budgets.enabled)
                    self.assertEqual(config.container.network, network)
                    self.assertEqual(config.container.pids_limit, 16)
                    self.assertEqual(config.container.lease_seconds, 60)
                    self.assertEqual(config.container.memory, memory)

    def test_invalid_container_and_budget_values(self):
        cases = [
            ("container", "image", ["", " ", None, 1, True, []]),
            ("container", "memory", ["", " ", "2gb", "2.5g", "-2g", "2 g", "2g\n", None, 2]),
            ("container", "cpus", ["", " ", "bad", "0", "-1", "nan", "inf", "1e999", None, 2, True]),
            ("container", "pids_limit", [15, -1, True, 16.0, "16", None]),
            ("container", "network", ["", " ", None, 1, False, []]),
            ("container", "lease_seconds", [59, -1, False, 60.0, "60", None]),
            ("budgets", "enabled", [0, 1, "false", "true", None, [], {}]),
            ("budgets", "max_total_tokens", [999, -1, True, 1000.0, "1000", None]),
            ("budgets", "max_cost_usd", [0, -1, True, False, "10", None, [], {},
                                         float("nan"), float("inf"), -float("inf"), 10 ** 400]),
        ]
        for section, setting, values in cases:
            for value in values:
                with self.subTest(section=section, setting=setting, value=value):
                    self.write_config({section: {setting: value}})
                    with self.assertRaisesRegex(ValueError, rf"{section}\.{setting}"):
                        load_config(self.path)

    def test_invalid_container_and_budget_sections_and_unknown_fields(self):
        for section in ("container", "budgets"):
            for value in (None, [], False, "invalid", {"typo": 1}):
                with self.subTest(section=section, value=value):
                    self.write_config({section: value})
                    with self.assertRaisesRegex(ValueError, section):
                        load_config(self.path)

    def test_invalid_budget_dataclass_does_not_replace_configuration(self):
        self.write_config({})
        with self.assertRaisesRegex(ValueError, "budgets.max_cost_usd"):
            save_config(replace(OcxConfig(), budgets=BudgetSpec(max_cost_usd=float("nan"))), self.path)
        self.assertEqual(self.path.read_text(), "{}")

    def test_valid_range_boundaries(self):
        for rows in (1, 20):
            with self.subTest(rows=rows):
                self.write_config({"ui": {"fresh_hours": 1, "ready_window_hours": 1, "max_card_rows": rows},
                                   "shunt": {"min_lines": 50}, "defaults": {"executor": "codex", "tier": 1}})
                self.assertEqual(load_config(self.path).max_card_rows, rows)

    def test_invalid_ranges_and_integer_types(self):
        cases = [("ui", "fresh_hours", [0, -1, True, 1.0, "2", None]),
                 ("ui", "ready_window_hours", [0, False, 2.5]),
                 ("ui", "max_card_rows", [0, 21, True, "5"]),
                 ("shunt", "min_lines", [49, False, 50.0]),
                 ("defaults", "tier", [0, 4, True, 2.0, "2"])]
        for section, setting, values in cases:
            for value in values:
                with self.subTest(section=section, setting=setting, value=value):
                    self.write_config({section: {setting: value}})
                    with self.assertRaisesRegex(ValueError, f"{section}\\.{setting}"):
                        load_config(self.path)

    def test_booleans_executor_and_model_are_strict(self):
        cases = [("ui", "master_always_on", [0, 1, "true", None]),
                 ("shunt", "enabled", [0, 1, "false", None]),
                 ("defaults", "executor", ["other", None, 1, []]),
                 ("shunt", "worker_model", ["", " ", None, 4])]
        for section, setting, values in cases:
            for value in values:
                with self.subTest(setting=setting, value=value):
                    self.write_config({section: {setting: value}})
                    with self.assertRaisesRegex(ValueError, setting):
                        load_config(self.path)

    def test_invalid_json_and_section_shapes(self):
        for raw in ("{broken", "[]", "null", '{"ui": []}', '{"shunt": null}',
                    '{"defaults": 2}', '{"projects": []}', '{"unknown": {}}', '{"ui": {"typo": 1}}'):
            with self.subTest(raw=raw):
                self.path.write_text(raw, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_config(self.path)
        self.path.write_bytes(b"\xff")
        with self.assertRaises(ValueError):
            load_config(self.path)

    def test_invalid_project_overrides(self):
        for overrides in (None, [], {"executor": "other"}, {"tier": True}, {"tier": 4},
                          {"acceptance_cmd": []}, {"model": 3}, {"typo": 1}):
            with self.subTest(overrides=overrides):
                self.write_config({"projects": {"repo-alpha": overrides}})
                with self.assertRaisesRegex(ValueError, "projects.repo-alpha"):
                    load_config(self.path)

    def test_resolve_project_defaults_does_not_mutate_configuration(self):
        config = OcxConfig(default_executor="codex", default_tier=1, projects={
            "repo-alpha": {"executor": "claude", "model": "worker-model", "acceptance_cmd": "python3 -m unittest"}})
        self.assertEqual(resolve_project_defaults(config, None), {
            "executor": "codex", "tier": 1, "model": None, "acceptance_cmd": None})
        self.assertEqual(resolve_project_defaults(config, "missing"), resolve_project_defaults(config, None))
        resolved = resolve_project_defaults(config, "repo-alpha")
        self.assertEqual(resolved, {"executor": "claude", "tier": 1, "model": "worker-model", "acceptance_cmd": "python3 -m unittest"})
        resolved["executor"] = "codex"
        self.assertEqual(config.projects["repo-alpha"]["executor"], "claude")

    def test_atomic_utf8_roundtrip_creates_parents(self):
        destination = self.root / "nested/config.json"
        config = OcxConfig(projects={"repo-alpha": {"model": "worker-α"}})
        actual_replace = os.replace
        with patch("ocx.config.os.replace", wraps=actual_replace) as replacement:
            self.assertEqual(save_config(config, destination), destination)
        replacement.assert_called_once()
        self.assertEqual(Path(replacement.call_args.args[0]).parent, destination.parent)
        self.assertEqual(load_config(destination), config)
        self.assertIn("worker-α", destination.read_text(encoding="utf-8"))
        self.assertIn('\n  "ui": {', destination.read_text(encoding="utf-8"))
        self.assertEqual(list(destination.parent.iterdir()), [destination])

    def test_failed_replace_preserves_existing_file_and_cleans_temp(self):
        self.write_config({"defaults": {"tier": 1}})
        original = self.path.read_bytes()
        with patch("ocx.config.os.replace", side_effect=OSError("replace failed")):
            with self.assertRaises(OSError):
                save_config(OcxConfig(), self.path)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.root.iterdir()), [self.path])

    def test_saving_invalid_dataclass_preserves_existing_file(self):
        self.write_config({})
        with self.assertRaises(ValueError):
            save_config(replace(OcxConfig(), shunt_min_lines=0), self.path)
        self.assertEqual(self.path.read_text(), "{}")

    def test_initialize_preserves_existing_preferences_unless_overwritten(self):
        save_config(OcxConfig(default_tier=1), self.path)
        self.assertEqual(save_default_config(self.path), self.path)
        self.assertEqual(load_config(self.path).default_tier, 1)
        save_default_config(self.path, overwrite=True)
        self.assertEqual(load_config(self.path), OcxConfig())


    def test_zero_or_sub_minimum_container_memory_is_rejected(self):
        for bad_mem in ("0", "0b", "0m", "0g", "1024", "1b", "2k", "4m"):
            with self.subTest(memory=bad_mem):
                self.write_config({"container": {"memory": bad_mem}})
                with self.assertRaises(ValueError):
                    load_config(self.path)


if __name__ == "__main__":
    unittest.main()
