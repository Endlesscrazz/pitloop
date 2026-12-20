"""Configuration validation, partial merges, and atomic persistence."""

from dataclasses import replace
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ocx.config import (
    default_config_path,
    load_config,
    load_guardrail_rules,
    load_workflow_policy,
    resolve_project_defaults,
    resolve_project_port_config,
    resolve_project_receipts_dir,
    resolve_project_review_spec,
    save_config,
    save_default_config,
)
from ocx.schema import (BudgetSpec, ContainerSpec, CriticReport, EscalationGateSpec,
                        GuardrailsSpec, HooksSpec, McpSpec, OcxConfig, OverrideSpec,
                        ReviewSpec, RoleBoundariesSpec, RolloverSpec, TopologyPolicySpec, WorkflowPolicySpec)



def setUpModule():
    temporary = tempfile.TemporaryDirectory(prefix="ocx-hermetic-")
    unittest.addModuleCleanup(temporary.cleanup)
    root = Path(temporary.name)
    environment = patch.dict(os.environ, {
        "HOME": str(root), "OCX_MODELS_PATH": str(root / "models.toml"),
        "OCX_CONFIG_PATH": str(root / "config.json"),
        "PITLOOP_PROFILES_PATH": str(root / "profiles.toml"),
    })
    environment.start()
    unittest.addModuleCleanup(environment.stop)
    os.environ.pop("PITLOOP_PROFILE", None)


class ConfigTests(unittest.TestCase):
    def test_acceptance_policy_defaults_and_project_override_roundtrip(self):
        self.write_config({
            "defaults": {"require_acceptance": True, "acceptance_cmd": "python3 -m unittest discover -s tests"},
            "projects": {"demo": {"require_acceptance": False, "acceptance_cmd": "true"}},
        })
        cfg = load_config(self.path)
        self.assertTrue(resolve_project_defaults(cfg, "other")["require_acceptance"])
        self.assertEqual(resolve_project_defaults(cfg, "other")["acceptance_cmd"],
                         "python3 -m unittest discover -s tests")
        self.assertFalse(resolve_project_defaults(cfg, "demo")["require_acceptance"])
        self.assertEqual(resolve_project_defaults(cfg, "demo")["acceptance_cmd"], "true")
        save_config(cfg, self.path)
        self.assertEqual(load_config(self.path), cfg)

    def test_acceptance_policy_inherits_mcp_guard_and_can_override_it(self):
        self.write_config({"mcp": {"require_acceptance": True}})
        self.assertTrue(resolve_project_defaults(load_config(self.path), "demo")["require_acceptance"])
        self.write_config({"mcp": {"require_acceptance": True}, "defaults": {"require_acceptance": False}})
        self.assertFalse(resolve_project_defaults(load_config(self.path), "demo")["require_acceptance"])

    def test_acceptance_policy_rejects_invalid_types(self):
        for scope in ("defaults", "projects"):
            for key, value in (("require_acceptance", "false"), ("require_acceptance", None),
                               ("require_acceptance", 1), ("acceptance_cmd", 123)):
                with self.subTest(scope=scope, key=key, value=value):
                    settings = {key: value}
                    self.write_config({scope: settings if scope == "defaults" else {"demo": settings}})
                    with self.assertRaisesRegex(ValueError, key):
                        load_config(self.path)

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ocx-config-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.path = self.root / "config.json"

    def write_config(self, payload):
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_guardrail_and_rollover_defaults_are_omitted(self):
        for payload in ({}, {"rollover": {}, "guardrails": {}},
                        {"rollover": RolloverSpec().to_dict(), "guardrails": GuardrailsSpec().to_dict()}):
            self.write_config(payload)
            config = load_config(self.path)
            self.assertEqual(config.rollover, RolloverSpec())
            self.assertEqual(config.guardrails, GuardrailsSpec())
            self.assertNotIn("rollover", config.to_dict())
            self.assertNotIn("guardrails", config.to_dict())

    def test_policy_roundtrip_and_nested_partial_defaults(self):
        self.write_config({"rollover": {"threshold_pct": 70, "extra_context_files": ["context/notes.md"]},
                           "guardrails": {"secrets_enabled": True, "git_enabled": True,
                                          "protected_branches": ["stable"], "allow_push_main_repos": ["repo-alpha"],
                                          "role_boundaries": {"enabled": True, "workspace_root": "/srv/work",
                                                              "projects_dir": "projects", "master_dirs": ["hub"],
                                                              "master_only_files": ["hub/state.md"]},
                                          "escalation_gate": {"enabled": True, "target_pattern": "^planner$",
                                                              "required_tags": ["[BLOCKER]"], "block_patterns": ["forbidden"],
                                                              "exempt_tags": ["[STATUS]"]}}})
        config = load_config(self.path)
        self.assertEqual(config.rollover, RolloverSpec(70, ("context/notes.md",)))
        self.assertEqual(config.guardrails.protected_branches, ("stable",))
        self.assertEqual(config.guardrails.role_boundaries.master_dirs, ("hub",))
        self.assertEqual(config.guardrails.escalation_gate.max_words, 180)
        self.assertEqual(config.guardrails.escalation_gate.required_tags, ("[BLOCKER]",))
        save_config(config, self.path)
        self.assertEqual(load_config(self.path), config)
        self.write_config({"guardrails": {"role_boundaries": {"enabled": True}}})
        config = load_config(self.path)
        self.assertEqual(config.guardrails.role_boundaries, RoleBoundariesSpec(enabled=True))
        self.assertEqual(config.guardrails.escalation_gate, EscalationGateSpec())

    def test_protect_pool_panes_roundtrips_and_rejects_non_bool(self):
        self.assertFalse(load_config(None).guardrails.protect_pool_panes)
        self.write_config({"guardrails": {"protect_pool_panes": True}})
        config = load_config(self.path)
        self.assertTrue(config.guardrails.protect_pool_panes)
        self.assertEqual(config.to_dict()["guardrails"]["protect_pool_panes"], True)
        save_config(config, self.path)
        self.assertEqual(load_config(self.path), config)
        for value in ("true", 1, None, [], 0):
            with self.subTest(value=value):
                self.write_config({"guardrails": {"protect_pool_panes": value}})
                with self.assertRaisesRegex(ValueError, "guardrails.protect_pool_panes must be a boolean"):
                    load_config(self.path)

    def test_rollover_telemetry_and_handoff_settings_roundtrip(self):
        self.write_config({"rollover": {"ctx_file_prefixes": ["custom-ctx-"],
                                        "handoff_dirs": ["docs/handoffs", "/srv/work/handoffs"],
                                        "context_window_tokens": 620000}})
        config = load_config(self.path)
        self.assertEqual(config.rollover.ctx_file_prefixes, ("custom-ctx-",))
        self.assertEqual(config.rollover.handoff_dirs, ("docs/handoffs", "/srv/work/handoffs"))
        self.assertEqual(config.rollover.context_window_tokens, 620000)
        self.assertEqual(config.to_dict()["rollover"], {
            "threshold_pct": 50, "extra_context_files": [], "ctx_file_prefixes": ["custom-ctx-"],
            "handoff_dirs": ["docs/handoffs", "/srv/work/handoffs"], "context_window_tokens": 620000,
        })
        save_config(config, self.path)
        self.assertEqual(load_config(self.path), config)
        self.write_config({"rollover": {"context_window_tokens": 0}})
        self.assertEqual(load_config(self.path).rollover, RolloverSpec())
        self.assertEqual(RolloverSpec(70, ("a.md",)).extra_context_files, ("a.md",))

    def test_rollover_telemetry_and_handoff_settings_reject_invalid_values(self):
        cases = [{"rollover": {"context_window_tokens": v}} for v in (-1, True, False, 1.5, 100.0, "1000", None)]
        for key in ("ctx_file_prefixes", "handoff_dirs"):
            cases.extend({"rollover": {key: v}} for v in (None, "text", {}, [""], [" "], [1], [False]))
        for payload in cases:
            with self.subTest(payload=payload):
                self.write_config(payload)
                with self.assertRaises(ValueError):
                    load_config(self.path)

    def test_policy_integer_boundaries(self):
        for threshold in (10, 95):
            self.write_config({"rollover": {"threshold_pct": threshold},
                               "guardrails": {"escalation_gate": {"max_words": 10}}})
            config = load_config(self.path)
            self.assertEqual(config.rollover.threshold_pct, threshold)
            self.assertEqual(config.guardrails.escalation_gate.max_words, 10)

    def test_policy_rejects_invalid_shapes_types_and_regexes(self):
        cases = []
        for section in ("rollover", "guardrails"):
            cases.extend({section: value} for value in (None, [], 1, False, "bad", {"typo": 1}))
        for value in (9, 96, True, 50.0, "50", None):
            cases.append({"rollover": {"threshold_pct": value}})
        for value in (9, True, 10.0, "10", None):
            cases.append({"guardrails": {"escalation_gate": {"max_words": value}}})
        for key in ("secrets_enabled", "git_enabled"):
            cases.extend({"guardrails": {key: v}} for v in (0, 1, None, "true", []))
        for nested in ("role_boundaries", "escalation_gate"):
            cases.extend({"guardrails": {nested: v}} for v in (None, [], False, {"typo": 1}, {"enabled": 1}))
        for key in ("workspace_root", "projects_dir"):
            cases.extend({"guardrails": {"role_boundaries": {key: v}}} for v in (1, None, False, []))
        for section, nested, keys in (("rollover", None, ("extra_context_files",)),
                                     ("guardrails", None, ("protected_branches", "allow_push_main_repos")),
                                     ("guardrails", "role_boundaries", ("master_dirs", "master_only_files")),
                                     ("guardrails", "escalation_gate", ("required_tags", "block_patterns", "exempt_tags"))):
            for key in keys:
                for value in (None, "text", {}, [""], [" "], [1], [False]):
                    entry = {key: value}
                    cases.append({section: {nested: entry} if nested else entry})
        cases.extend({"guardrails": {"escalation_gate": {"target_pattern": value}}}
                     for value in (1, None, [], "["))
        cases.append({"guardrails": {"escalation_gate": {"block_patterns": ["["]}}})
        cases.extend({"guardrails": {key: value}} for key, values in (
            ("required_commit_email_domain", (1, None, [], False)), ("fire_log_path", (1, None, [], False)),
            ("deny_all_force_push", (0, 1, None, "true", [])),
            ("rule_id_map", (None, [], "x", 1, {"": "RULE-1"}, {"secrets": ""}, {"secrets": 1}, {"secrets": None})))
            for value in values)
        cases.extend({"guardrails": {"escalation_gate": {"master_blocked_target_pattern": value}}}
                     for value in (1, None, [], "["))
        cases.extend({"guardrails": {"escalation_gate": {"shell_target_pattern": value}}}
                     for value in (1, None, [], False, "["))
        cases.extend({"guardrails": {"escalation_gate": {"inbox_path": value}}} for value in (1, None, [], False))
        for payload in cases:
            with self.subTest(payload=payload):
                self.write_config(payload)
                with self.assertRaises(ValueError):
                    load_config(self.path)

    def test_parity_fields_roundtrip_and_default_to_omitted(self):
        self.write_config({"guardrails": {
            "required_commit_email_domain": "@example.com", "deny_all_force_push": True,
            "fire_log_path": "~/fired.log", "rule_id_map": {"secrets": "RULE-0001", "git_force_push": "RULE-0002"},
            "escalation_gate": {"master_blocked_target_pattern": "^executor",
                                "shell_target_pattern": "^w9:pA$", "inbox_path": "inbox/INBOX.md"}}})
        config = load_config(self.path)
        guardrails = config.guardrails
        self.assertEqual(guardrails.required_commit_email_domain, "@example.com")
        self.assertTrue(guardrails.deny_all_force_push)
        self.assertEqual(guardrails.fire_log_path, "~/fired.log")
        self.assertEqual(guardrails.rule_id_map, {"secrets": "RULE-0001", "git_force_push": "RULE-0002"})
        self.assertEqual(guardrails.escalation_gate.master_blocked_target_pattern, "^executor")
        self.assertEqual(guardrails.escalation_gate.shell_target_pattern, "^w9:pA$")
        self.assertEqual(guardrails.escalation_gate.inbox_path, "inbox/INBOX.md")
        save_config(config, self.path)
        self.assertEqual(load_config(self.path), config)
        defaults = GuardrailsSpec()
        self.assertEqual((defaults.required_commit_email_domain, defaults.deny_all_force_push,
                          defaults.fire_log_path, defaults.rule_id_map), ("", False, "", {}))
        self.assertEqual(EscalationGateSpec().master_blocked_target_pattern, "")
        self.assertEqual((EscalationGateSpec().shell_target_pattern, EscalationGateSpec().inbox_path), ("", ""))
        self.assertEqual(EscalationGateSpec().to_dict()["inbox_path"], "")
        self.assertNotIn("guardrails", OcxConfig().to_dict())

    def test_invalid_policy_dataclass_does_not_replace_file(self):
        self.write_config({})
        for config in (replace(OcxConfig(), rollover=RolloverSpec(threshold_pct=96)),
                       replace(OcxConfig(), guardrails=GuardrailsSpec(
                           escalation_gate=EscalationGateSpec(target_pattern="[")))):
            with self.assertRaises(ValueError):
                save_config(config, self.path)
            self.assertEqual(self.path.read_text(), "{}")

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

    def test_pool_scope_roundtrip_default_and_rejects_non_strings(self):
        self.assertNotIn("pool_session", OcxConfig().to_dict()["defaults"])
        self.assertNotIn("pool_tab", OcxConfig().to_dict()["defaults"])
        self.write_config({"defaults": {"pool_session": " demo-session ", "pool_tab": "executor-sessions"}})
        config = load_config(self.path)
        self.assertEqual((config.default_pool_session, config.default_pool_tab), ("demo-session", "executor-sessions"))
        save_config(config, self.path)
        reloaded = load_config(self.path)
        self.assertEqual((reloaded.default_pool_session, reloaded.default_pool_tab), ("demo-session", "executor-sessions"))
        self.assertEqual(reloaded.to_dict()["defaults"]["pool_session"], "demo-session")
        self.write_config({"defaults": {"pool_session": "  ", "pool_tab": ""}})
        cleared = load_config(self.path)
        self.assertEqual((cleared.default_pool_session, cleared.default_pool_tab), ("", ""))
        self.assertNotIn("pool_session", cleared.to_dict()["defaults"])
        for key in ("pool_session", "pool_tab"):
            for value in (None, 3, True, ["demo-session"]):
                with self.subTest(key=key, value=value):
                    self.write_config({"defaults": {key: value}})
                    with self.assertRaisesRegex(ValueError, f"defaults\\.{key}"):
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

    def test_project_verify_timeout_and_receipts_dir_are_accepted(self):
        for overrides in ({"verify_timeout_sec": 600, "receipts_dir": "artifacts/receipts"},
                          {"verify_timeout_sec": 0.5, "receipts_dir": "~/receipts"},
                          {"verify_timeout_sec": None, "receipts_dir": None}):
            with self.subTest(overrides=overrides):
                self.write_config({"projects": {"repo-alpha": overrides}})
                config = load_config(self.path)
                resolved = resolve_project_defaults(config, "repo-alpha")
                self.assertEqual(resolved["verify_timeout_sec"], overrides["verify_timeout_sec"])
                self.assertEqual(resolved["receipts_dir"], overrides["receipts_dir"])

    def test_project_port_settings_are_accepted_and_resolved(self):
        self.write_config({"projects": {"repo-alpha": {
            "port_range": [41000, 41999], "port_env_var": "APP_PORT", "compose_teardown_cmd": ["guard", "down"]}}})
        config = load_config(self.path)
        self.assertEqual(resolve_project_port_config(config, "repo-alpha"), {
            "port_range": (41000, 41999), "env_var": "APP_PORT", "teardown_cmd": ["guard", "down"]})
        self.assertIsNone(resolve_project_port_config(config, "other"))
        self.write_config({"projects": {"repo-alpha": {"port_range": [2000, 2000]}}})
        self.assertEqual(resolve_project_port_config(load_config(self.path), "repo-alpha"),
                         {"port_range": (2000, 2000), "env_var": "TEST_DB_PORT", "teardown_cmd": None})

    def test_invalid_project_port_settings_fail_closed(self):
        cases = (
            ("port_range", [[1], [1, 2, 3], "41000-41999", [1023, 2000], [3000, 2000], [1024, 65536],
                            [True, 2000], [1024.0, 2000], {}, 41000]),
            ("port_env_var", ["", "1BAD", "BAD-NAME", "has space", 3, True, "COMPOSE_PROJECT_NAME"]),
            ("compose_teardown_cmd", [[], "docker down", [""], [" "], ["ok", 3], {}]),
        )
        for setting, values in cases:
            for value in values:
                with self.subTest(setting=setting, value=value):
                    self.write_config({"projects": {"repo-alpha": {setting: value}}})
                    with self.assertRaisesRegex(ValueError, f"projects.repo-alpha.{setting}"):
                        load_config(self.path)

    def test_invalid_project_verify_timeout_and_receipts_dir(self):
        for setting, values in (("verify_timeout_sec", [0, -1, -0.5, True, False, "60", [], float("inf"), float("nan")]),
                                ("receipts_dir", ["", "   ", 3, True, [], {}])):
            for value in values:
                with self.subTest(setting=setting, value=value):
                    self.path.write_text(json.dumps({"projects": {"repo-alpha": {setting: value}}}), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, f"projects.repo-alpha.{setting}"):
                        load_config(self.path)

    def test_resolve_project_receipts_dir_expands_home_and_anchors_relative_paths(self):
        config = OcxConfig(projects={
            "rel": {"receipts_dir": "artifacts/receipts"}, "abs": {"receipts_dir": "/var/receipts"},
            "home": {"receipts_dir": "~/receipts"}, "none": {}})
        self.assertEqual(resolve_project_receipts_dir(config, "rel", "/work/repo-alpha"),
                         Path("/work/repo-alpha/artifacts/receipts"))
        self.assertEqual(resolve_project_receipts_dir(config, "abs", "/work/repo-alpha"), Path("/var/receipts"))
        self.assertEqual(resolve_project_receipts_dir(config, "home", "/work/repo-alpha"),
                         Path(os.path.expanduser("~/receipts")))
        self.assertIsNone(resolve_project_receipts_dir(config, "none", "/work/repo-alpha"))
        self.assertIsNone(resolve_project_receipts_dir(config, None, "/work/repo-alpha"))

    def test_protected_remote_patterns_default_and_override(self):
        self.assertEqual(GuardrailsSpec().protected_remote_patterns, ("wave/*", "release/*", "stage/*", "integ/*"))
        self.write_config({"guardrails": {"protected_remote_patterns": ["hotfix/*"]}})
        self.assertEqual(load_config(self.path).guardrails.protected_remote_patterns, ("hotfix/*",))
        self.write_config({"guardrails": {"protected_remote_patterns": "wave/*"}})
        with self.assertRaises(ValueError):
            load_config(self.path)

    def test_resolve_project_defaults_does_not_mutate_configuration(self):
        config = OcxConfig(default_executor="codex", default_tier=1, projects={
            "repo-alpha": {"executor": "claude", "model": "worker-model", "acceptance_cmd": "python3 -m unittest"}})
        self.assertEqual(resolve_project_defaults(config, None), {
            "executor": "codex", "tier": 1, "model": None, "acceptance_cmd": None,
            "verify_timeout_sec": None, "receipts_dir": None, "require_acceptance": False})
        self.assertEqual(resolve_project_defaults(config, "missing"), resolve_project_defaults(config, None))
        resolved = resolve_project_defaults(config, "repo-alpha")
        self.assertEqual(resolved, {"executor": "claude", "tier": 1, "model": "worker-model", "acceptance_cmd": "python3 -m unittest",
                                    "verify_timeout_sec": None, "receipts_dir": None, "require_acceptance": False})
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


    def test_override_exclude_paths_default_roundtrip_and_validation(self):
        self.assertEqual(OcxConfig().override, OverrideSpec())
        self.assertNotIn("override", OcxConfig().to_dict())
        self.write_config({"override": {"exclude_paths": [" /opt/work ", "/srv/other"]}})
        loaded = load_config(self.path)
        self.assertEqual(loaded.override.exclude_paths, ("/opt/work", "/srv/other"))
        saved = save_config(loaded, self.root / "saved.json")
        self.assertEqual(json.loads(saved.read_text(encoding="utf-8"))["override"], {"exclude_paths": ["/opt/work", "/srv/other"]})
        self.assertEqual(load_config(saved).override, loaded.override)
        self.write_config({"override": {}})
        self.assertEqual(load_config(self.path).override.exclude_paths, ())
        for bad in ({"override": {"exclude_paths": "/opt/work"}},
                    {"override": {"exclude_paths": [""]}},
                    {"override": {"exclude_paths": [3]}},
                    {"override": {"unknown": []}},
                    {"override": []}):
            with self.subTest(bad=bad):
                self.write_config(bad)
                with self.assertRaises(ValueError):
                    load_config(self.path)

    def test_zero_or_sub_minimum_container_memory_is_rejected(self):
        for bad_mem in ("0", "0b", "0m", "0g", "1024", "1b", "2k", "4m"):
            with self.subTest(memory=bad_mem):
                self.write_config({"container": {"memory": bad_mem}})
                with self.assertRaises(ValueError):
                    load_config(self.path)

    def test_review_defaults(self):
        review = OcxConfig().review
        self.assertEqual(review.max_rounds_by_tier, {1: 1, 2: 2, 3: 3})
        self.assertEqual(review.evidence_bloat_ratio, 5.0)
        self.assertEqual(review.evidence_bloat_min_files, 25)
        self.assertEqual(load_config(self.path).review, review)

    def test_review_overrides_merge_and_roundtrip(self):
        cases = (
            ({"max_rounds_by_tier": {"1": 0, "2": 1, "3": 2}}, {1: 0, 2: 1, 3: 2}),
            ({"max_rounds_by_tier": {"2": 1}}, {1: 1, 2: 1, 3: 3}),
            ({"max_rounds_by_tier": {"3": 5}}, {1: 1, 2: 2, 3: 5}),
        )
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.write_config({"review": {**raw, "evidence_bloat_ratio": 3, "evidence_bloat_min_files": 10}})
                config = load_config(self.path)
                self.assertEqual(config.review.max_rounds_by_tier, expected)
                self.assertEqual(config.review.evidence_bloat_ratio, 3.0)
                self.assertIs(type(config.review.evidence_bloat_ratio), float)
                self.assertEqual(config.review.evidence_bloat_min_files, 10)
                save_config(config, self.path)
                self.assertEqual(load_config(self.path), config)
                saved = json.loads(self.path.read_text(encoding="utf-8"))
                self.assertEqual(saved["review"], config.review.to_dict())

    def test_invalid_review_values_are_rejected(self):
        bad = (
            {"max_rounds_by_tier": {"1": True}},
            {"max_rounds_by_tier": {"1": -1}},
            {"max_rounds_by_tier": {"1": 6}},
            {"max_rounds_by_tier": {"1": 1.5}},
            {"max_rounds_by_tier": {"4": 1}},
            {"max_rounds_by_tier": {"0": 1}},
            {"max_rounds_by_tier": {"x": 1}},
            {"max_rounds_by_tier": [1, 2, 3]},
            {"evidence_bloat_ratio": True},
            {"evidence_bloat_ratio": "5"},
            {"evidence_bloat_ratio": float("nan")},
            {"evidence_bloat_ratio": float("inf")},
            {"evidence_bloat_ratio": 0.99},
            {"evidence_bloat_ratio": 10 ** 400},
            {"evidence_bloat_min_files": 0},
            {"evidence_bloat_min_files": True},
            {"evidence_bloat_min_files": 2.5},
            {"unknown_setting": 1},
        )
        for review in bad:
            with self.subTest(review=review):
                self.write_config({"review": review})
                with self.assertRaises(ValueError):
                    load_config(self.path)
                self.write_config({"projects": {"repo-alpha": {"review": review}}})
                with self.assertRaises(ValueError):
                    load_config(self.path)
        self.write_config({"review": "strict"})
        with self.assertRaises(ValueError):
            load_config(self.path)

    def test_resolve_project_review_spec_merges_project_over_global(self):
        self.write_config({
            "review": {"max_rounds_by_tier": {"3": 4}, "evidence_bloat_ratio": 8},
            "projects": {
                "repo-alpha": {"review": {"max_rounds_by_tier": {"1": 0, "2": 1}, "evidence_bloat_min_files": 40}},
                "repo-beta": {"tier": 1},
            },
        })
        config = load_config(self.path)
        alpha = resolve_project_review_spec(config, "repo-alpha")
        self.assertEqual(alpha.max_rounds_by_tier, {1: 0, 2: 1, 3: 4})
        self.assertEqual(alpha.evidence_bloat_ratio, 8.0)
        self.assertEqual(alpha.evidence_bloat_min_files, 40)
        for project in ("repo-beta", "unknown", None):
            self.assertEqual(resolve_project_review_spec(config, project), config.review)
        self.assertEqual(config.review.max_rounds_by_tier, {1: 1, 2: 2, 3: 4})
        full = {"max_rounds_by_tier": {"1": 0, "2": 1, "3": 2}}
        self.write_config({"projects": {"repo-alpha": {"review": full}}})
        self.assertEqual(resolve_project_review_spec(load_config(self.path), "repo-alpha").max_rounds_by_tier,
                         {1: 0, 2: 1, 3: 2})
        self.assertIsInstance(resolve_project_review_spec(OcxConfig(), None), ReviewSpec)


class WorkspacePolicyConfigTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="ocx-policy-")
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "config.json"

    def write_config(self, payload):
        self.path.write_text(json.dumps(payload), encoding="utf-8")

    def test_defaults_keep_the_serialized_shape(self):
        config = OcxConfig()
        self.assertEqual((config.hooks, config.mcp), (HooksSpec(), McpSpec()))
        self.assertFalse(config.review.enforce_opposite_vendor)
        payload = config.to_dict()
        self.assertNotIn("hooks", payload)
        self.assertNotIn("mcp", payload)
        self.assertNotIn("enforce_opposite_vendor", payload["review"])
        self.assertEqual(ReviewSpec().to_dict(), {
            "max_rounds_by_tier": {"1": 1, "2": 2, "3": 3}, "evidence_bloat_ratio": 5.0, "evidence_bloat_min_files": 25,
        })

    def test_policy_sections_parse_merge_and_round_trip(self):
        self.write_config({
            "review": {"enforce_opposite_vendor": True},
            "hooks": {"rollover_enabled": False},
            "mcp": {"require_allowed_paths": True},
        })
        config = load_config(self.path)
        self.assertTrue(config.review.enforce_opposite_vendor)
        self.assertEqual(config.hooks, HooksSpec(enabled=True, rollover_enabled=False))
        self.assertEqual(config.mcp, McpSpec(enabled=True, require_allowed_paths=True, require_acceptance=False))
        save_config(config, self.path)
        self.assertEqual(load_config(self.path), config)
        saved = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertIs(saved["review"]["enforce_opposite_vendor"], True)
        self.assertEqual(saved["hooks"], {"enabled": True, "rollover_enabled": False})

    def test_project_review_override_can_enable_enforcement(self):
        self.write_config({"projects": {"repo-alpha": {"review": {"enforce_opposite_vendor": True}}}})
        config = load_config(self.path)
        self.assertFalse(resolve_project_review_spec(config, None).enforce_opposite_vendor)
        self.assertTrue(resolve_project_review_spec(config, "repo-alpha").enforce_opposite_vendor)
        global_on = replace(OcxConfig(), review=ReviewSpec(enforce_opposite_vendor=True))
        self.assertTrue(resolve_project_review_spec(global_on, "repo-alpha").enforce_opposite_vendor)

    def test_invalid_policy_values_are_rejected(self):
        for payload in ({"hooks": {"enabled": 1}}, {"hooks": {"unknown": True}}, {"mcp": {"enabled": "yes"}},
                        {"mcp": {"require_acceptance": None}}, {"mcp": {"bogus": False}}, {"mcp": []},
                        {"review": {"enforce_opposite_vendor": 1}},
                        {"projects": {"repo-alpha": {"review": {"enforce_opposite_vendor": "x"}}}}):
            with self.subTest(payload=payload):
                self.write_config(payload)
                with self.assertRaises(ValueError):
                    load_config(self.path)


class ResolveReviewSpecValidationTests(unittest.TestCase):
    def test_invalid_base_review_is_rejected_with_and_without_project_override(self):
        bad_specs = (
            ReviewSpec(max_rounds_by_tier={1: 1, 2: 99, 3: 3}),
            ReviewSpec(max_rounds_by_tier={1: 1, 2: 2, 3: 3, 4: 1}),
            ReviewSpec(max_rounds_by_tier={1: True, 2: 2, 3: 3}),
            ReviewSpec(evidence_bloat_ratio=float("nan")),
            ReviewSpec(evidence_bloat_ratio=0.5),
            ReviewSpec(evidence_bloat_min_files=0),
            ReviewSpec(evidence_bloat_min_files=True),
        )
        projects = {"repo-alpha": {"review": {"max_rounds_by_tier": {"1": 0}}}, "repo-beta": {"tier": 1}}
        for spec in bad_specs:
            for project in (None, "unknown", "repo-alpha", "repo-beta"):
                with self.subTest(spec=spec, project=project):
                    config = OcxConfig(review=spec, projects=projects)
                    with self.assertRaises(ValueError):
                        resolve_project_review_spec(config, project)

    def test_valid_base_review_is_returned_normalized(self):
        config = OcxConfig(review=ReviewSpec(evidence_bloat_ratio=3), projects={"repo-alpha": {"review": {"evidence_bloat_min_files": 9}}})
        self.assertEqual(resolve_project_review_spec(config, None), config.review)
        merged = resolve_project_review_spec(config, "repo-alpha")
        self.assertEqual((merged.evidence_bloat_ratio, merged.evidence_bloat_min_files), (3.0, 9))


class CriticReportDeltaTests(unittest.TestCase):
    def make(self, **extra):
        return CriticReport(
            project="repo-alpha", task_id="t1", round_num=1, reviewer="claude", model="m",
            base_sha="a", head_sha="b", verdict="approve", blockers=(), notes=(),
            summary="ok", duration_sec=1.0, created_at="2026-01-01T00:00:00Z", **extra,
        )

    def test_defaults_do_not_change_serialized_payload(self):
        payload = self.make().to_dict()
        for key in ("review_mode", "prior_head_sha", "downgraded_count"):
            self.assertNotIn(key, payload)
        self.assertEqual(payload, self.make(review_mode="full", prior_head_sha=None, downgraded_count=0).to_dict())

    def test_non_default_delta_metadata_is_serialized(self):
        payload = self.make(review_mode="delta", prior_head_sha="abc123", downgraded_count=2).to_dict()
        self.assertEqual((payload["review_mode"], payload["prior_head_sha"], payload["downgraded_count"]),
                         ("delta", "abc123", 2))
        self.assertEqual(list(self.make(downgraded_count=1).to_dict())[-1], "downgraded_count")
        self.assertNotIn("review_mode", self.make(downgraded_count=1).to_dict())


WORKFLOW_TOML = """
[rollover]
generic_role_tokens = ["planner", "executor"]
request_handoff_template = "Write a handoff for {role}."
resume_nudge_template = "Resume from {path}."
session_start_prefix_template = "Session {n}:"
fallback_warning_template = "No handoff found for {role}."
fallback_next_actions = ["Read the plan", "Run the tests"]

[tokens]
codex_sessions_dirs = ["~/sessions-a", "~/sessions-b"]
projects_subroots = ["projects"]

[topology]
default_actor = "lead"
recommendation_label = "Lead recommends"

[skills]
global_dir = "~/skills"
canonical_dir = "~/skills/canonical"

[arch_sync]
status_filename = "STATUS.md"
north_star_path = "docs/NORTH_STAR.md"
project_dirs = ["projects"]
extra_project_subdirs = ["apps", "libs"]
"""


class ProfilePolicyFileTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="profile-policy-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.config = self.root / "config.json"
        self.config.write_text("{}")

    def test_guardrail_rules_load_beside_config_json_and_stay_out_of_config_json(self):
        from tests.test_guardrails_profile_separation import PARITY_RULES_TOML

        (self.root / "guardrail_rules.toml").write_text(PARITY_RULES_TOML, encoding="utf-8")
        config = load_config(self.config)
        rules = config.guardrails.rules
        self.assertEqual(rules.source, str(self.root / "guardrail_rules.toml"))
        self.assertEqual((rules.error, rules.diagnostics), ("", ()))
        self.assertEqual(rules.subagent_tier.rules.claude_inheriting_types,
                         ("", "general-purpose", "claude", "explore", "plan"))
        self.assertIs(rules.subagent_tier.rules.invoke_subagent_require_explicit_model, True)
        self.assertNotIn("rules", config.guardrails.to_dict())
        self.assertEqual(config.guardrails, GuardrailsSpec())  # file contents never change config equality
        for source in (self.root, self.config, self.root / "guardrail_rules.toml"):
            with self.subTest(source=source):
                self.assertEqual(load_guardrail_rules(source), rules)
        self.config.write_text(json.dumps({"guardrails": {"rules": {}}}))
        with self.assertRaisesRegex(ValueError, "Unknown guardrails setting: rules"):
            load_config(self.config)

    def test_guardrail_rules_default_location_and_missing_file(self):
        with patch.dict(os.environ, {"OCX_CONFIG_PATH": str(self.config)}):
            rules = load_guardrail_rules()
        self.assertEqual(rules.source, str(self.root / "guardrail_rules.toml"))
        self.assertIsNone(rules.subagent_tier)
        self.assertIn("file not found", rules.error)
        self.assertIn("Create the file", rules.error)
        self.assertEqual(rules.pool_panes.deny_reason,
                         "Do not close executor pool panes. Release the slot with 'pitloop clean <task_id>' instead.")

    def test_unreadable_guardrail_rules_never_raise(self):
        (self.root / "guardrail_rules.toml").mkdir()
        rules = load_guardrail_rules(self.root)
        self.assertIsNone(rules.subagent_tier)
        self.assertIn("cannot read the file", rules.error)
        (self.root / "guardrail_rules.toml").rmdir()
        (self.root / "guardrail_rules.toml").write_bytes(b"\xff\xfe[")
        self.assertIn("cannot read the file", load_guardrail_rules(self.root).error)
        self.assertIn("cannot read the file", load_config(self.config).guardrails.rules.error)  # never raises

    def test_guardrail_rules_pool_panes_override_and_bad_values(self):
        path = self.root / "guardrail_rules.toml"
        path.write_text('[pool_panes]\ndeny_reason = "Keep slots."\n', encoding="utf-8")
        rules = load_guardrail_rules(self.root)
        self.assertEqual(rules.pool_panes.deny_reason, "Keep slots.")
        self.assertIn("missing table [subagent_tier]", rules.error)
        path.write_text("pool_panes = 3\n", encoding="utf-8")
        self.assertIn("[pool_panes] must be a table", "\n".join(load_guardrail_rules(self.root).diagnostics))
        path.write_text('[pool_panes]\ndeny_reason = ""\n', encoding="utf-8")
        rules = load_guardrail_rules(self.root)
        self.assertIn("deny_reason must be a non-empty string", "\n".join(rules.diagnostics))
        self.assertTrue(rules.pool_panes.deny_reason.startswith("Do not close executor pool panes."))

    def test_workflow_policy_loads_every_section(self):
        (self.root / "workflow.toml").write_text(WORKFLOW_TOML, encoding="utf-8")
        policy = load_workflow_policy(self.config)
        self.assertEqual(policy.diagnostics, ())
        self.assertEqual(policy.source, str(self.root / "workflow.toml"))
        self.assertEqual(policy.rollover.generic_role_tokens, ("planner", "executor"))
        self.assertEqual(policy.rollover.fallback_next_actions, ("Read the plan", "Run the tests"))
        self.assertEqual(policy.rollover.request_handoff_template, "Write a handoff for {role}.")
        self.assertEqual(policy.rollover.resume_nudge_template, "Resume from {path}.")
        self.assertEqual(policy.rollover.session_start_prefix_template, "Session {n}:")
        self.assertEqual(policy.rollover.fallback_warning_template, "No handoff found for {role}.")
        self.assertEqual(policy.tokens.codex_sessions_dirs, ("~/sessions-a", "~/sessions-b"))
        self.assertEqual(policy.tokens.projects_subroots, ("projects",))
        self.assertEqual(policy.topology, TopologyPolicySpec("lead", "Lead recommends"))
        self.assertEqual((policy.skills.global_dir, policy.skills.canonical_dir), ("~/skills", "~/skills/canonical"))
        self.assertEqual(policy.arch_sync.status_filename, "STATUS.md")
        self.assertEqual(policy.arch_sync.north_star_path, "docs/NORTH_STAR.md")
        self.assertEqual(policy.arch_sync.project_dirs, ("projects",))
        self.assertEqual(policy.arch_sync.extra_project_subdirs, ("apps", "libs"))
        self.assertEqual(load_workflow_policy(self.root), policy)
        self.assertEqual(load_workflow_policy(self.root / "workflow.toml"), policy)

    def test_workflow_policy_missing_or_malformed_returns_neutral_defaults(self):
        neutral = WorkflowPolicySpec()
        self.assertEqual((neutral.topology.default_actor, neutral.topology.recommendation_label),
                         ("planner", "Planner recommends"))
        self.assertEqual((neutral.tokens.projects_subroots, neutral.arch_sync.extra_project_subdirs), ((), ()))
        self.assertEqual(neutral.rollover.request_handoff_template, "")
        with patch.dict(os.environ, {"OCX_CONFIG_PATH": str(self.config)}):
            missing = load_workflow_policy()
        self.assertEqual(replace(missing, source="", diagnostics=()), neutral)
        self.assertIn("file not found", missing.diagnostics[0])
        for content in ("[rollover\n", "\xff", "[topology]\ndefault_actor = ["):
            with self.subTest(content=content):
                (self.root / "workflow.toml").write_text(content, encoding="utf-8", errors="surrogateescape")
                policy = load_workflow_policy(self.root)
                self.assertEqual(replace(policy, source="", diagnostics=()), neutral)
                self.assertEqual(len(policy.diagnostics), 1)

    def test_workflow_policy_unknown_handoff_dirs_and_bad_types_are_diagnostics(self):
        (self.root / "workflow.toml").write_text(
            'arch_sync = []\n[rollover]\nhandoff_dirs = ["x"]\ngeneric_role_tokens = "planner"\nresume_nudge_template = 4\n'
            '[topology]\ndefault_actor = "lead"\nenabled = true\n[future]\nx = 1\n[skills]\nglobal_dir = "~/s"\n',
            encoding="utf-8")
        policy = load_workflow_policy(self.root)
        self.assertFalse(hasattr(policy.rollover, "handoff_dirs"))
        self.assertEqual(policy.rollover.generic_role_tokens, ())
        self.assertEqual(policy.rollover.resume_nudge_template, "")
        self.assertEqual(policy.topology.default_actor, "lead")
        self.assertEqual(policy.skills.global_dir, "~/s")
        notes = "\n".join(policy.diagnostics)
        for text in ("key rollover.handoff_dirs", "rollover.handoff_dirs is the only handoff authority",
                     "rollover.generic_role_tokens must be a list of strings",
                     "rollover.resume_nudge_template must be a string", "key topology.enabled",
                     "table [future]", "[arch_sync] must be a table; using defaults"):
            self.assertIn(text, notes)
        self.assertEqual(len(policy.diagnostics), 6)
        self.assertEqual(policy.arch_sync, WorkflowPolicySpec().arch_sync)


if __name__ == "__main__":
    unittest.main()
