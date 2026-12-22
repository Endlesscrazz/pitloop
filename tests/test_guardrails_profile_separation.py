"""Profile-driven guardrail rules: oracle parity, bounded fail-closed, and vendor-free core code."""

import ast
import json
from pathlib import Path
import re
import tempfile
import tomllib
import unittest

from ocx.config import load_config, load_guardrail_rules, parse_guardrail_rules
from ocx.guardrails import _subagent_tier_decision, evaluate_guardrails, evaluate_subagent_tier
from ocx.routing_policy import VALID_DELEGATION_CLASSES, resolve_delegation
from ocx.schema import DEFAULT_POOL_PANE_REASON, GuardrailRulesSpec, GuardrailsSpec

ROOT = Path(__file__).resolve().parents[1]
ORACLE = ROOT / "tests" / "fixtures" / "subagent_tier_parity_oracle.json"
GUARDRAILS_SOURCE = ROOT / "src" / "pitloop" / "guardrails.py"

# Rules that reproduce the pre-profile subagent tier behaviour exactly.
PARITY_RULES_TOML = r"""# Profile rules that reproduce the pre-profile subagent tier behaviour exactly (test fixture).
[pool_panes]
deny_reason = "Do not close executor pool panes. Release the slot with 'pitloop clean <task_id>' instead."

[subagent_tier.patterns]
frontier_reason = '(?:OPUS|FRONTIER)-REASON:[ \t]*\S'
standard_reason = '(?:SONNET|PRO)-REASON:[ \t]*\S'
routine_description = '(?i)\b(?:grep|read|search|inventory|extract|count|research|list|scan|find|locate|trace)\b'
judgment_description = '(?i)\b(?:review|diff|draft|fold|checklist|simplify|write|rewrite|build|fix|adapt|merge|design|root[- ]cause|judge|frame|packet|runbook|script|harness|tests?|cross-review|cut|bisect|replay|amend|guard|audit|assertion|triage|mock|visual|verify)\b'
malformed_model = '(?i)^(?:claude-)?(?:sonnet|opus|haiku|fable)-\d+\.\d+$'
frontier_model = '(?i)(?:^|-)(?:opus|fable)(?:-|$)'
cheap_model = '(?i)(?:^|-)haiku(?:-|$)'

[subagent_tier.rules]
invoke_subagent_exempt_types = ["image-generator"]
invoke_subagent_require_explicit_model = true
invoke_subagent_block_self_type = "self"
invoke_subagent_restricted_research_type = "research"
invoke_subagent_restricted_research_models = ["pro"]
claude_frontier_exempt_prefixes = ["designer"]
claude_fork_type = "fork"
claude_inheriting_types = ["", "general-purpose", "claude", "explore", "plan"]
claude_explore_type = "explore"
claude_general_types = ["", "general-purpose"]
claude_lens_prefix = "lens"

[subagent_tier.messages]
invoke_explicit_model = "Explicit Model required on invoke_subagent (do not inherit the frontier planner model): use Model='flash_lite' for bulk reads/inventories, Model='flash' for simple research, or pass FRONTIER-REASON: <why> in Prompt."
invoke_block_self = "Avoid cloning the frontier planner via TypeName='self': dispatch code/PR work with pitloop_dispatch (isolated worktree executor) or use TypeName='research' with Model='flash_lite'/'flash'; pass FRONTIER-REASON: <why> only when a self-clone is strictly required."
invoke_restricted_research = "Routine research subagents must use Model='flash_lite' or Model='flash', not 'pro' (unless PRO-REASON: <why> is given)."
malformed_model = "Malformed Claude model ID: use a model alias or a hyphenated version, not a dot version."
frontier_reason_required = "Frontier subagents require OPUS-REASON: <why> or FRONTIER-REASON: <why> in prompt."
routine_fork = "Routine fork subagents inherit the frontier planner; use a cheap worker or pass FRONTIER-REASON: <why> in prompt."
explicit_model_required = "Explicit model required for inheriting Claude agents; use model='haiku' for routine work."
routine_explore = "Routine exploration must use model='haiku' unless SONNET-REASON: <why> or PRO-REASON: <why> is given in prompt."
routine_lens = "Routine lens reads must use model='haiku'; reserve higher tiers for judgment work or pass SONNET-REASON: <why> in prompt."
"""


def parity_rules(source="parity_rules.toml"):
    """The parity profile rules as the loader parses them."""
    rules = parse_guardrail_rules(tomllib.loads(PARITY_RULES_TOML), source)
    assert rules.subagent_tier is not None and not rules.error and not rules.diagnostics, rules
    return rules


def payload(harness, name, args):
    if harness == "agy":
        return {"toolCall": {"name": name, "args": args}}
    return {"tool_name": name, "tool_input": args}


SUBAGENT_CALLS = (("agy", "invoke_subagent", {"TypeName": "research", "Model": "flash"}),
                  ("claude", "Agent", {"subagent_type": "reader-x"}),
                  ("claude", "Task", {"subagent_type": "reader-x"}))


class OracleParityTests(unittest.TestCase):
    """Every recorded baseline case gives the same (action, rule, reason) under the parity profile."""

    @classmethod
    def setUpClass(cls):
        cls.cases = json.loads(ORACLE.read_text(encoding="utf-8"))["cases"]
        cls.rules = parity_rules()

    def test_oracle_covers_every_deny_branch_and_both_tool_families(self):
        deny_branches = {c["branch"] for c in self.cases if ".deny." in c["branch"]}
        self.assertEqual(len(deny_branches), 9)
        reasons = {c["expected"]["reason"] for c in self.cases if c["expected"]["action"] == "deny"}
        self.assertEqual(reasons, set(vars(self.rules.subagent_tier.messages).values()))
        self.assertEqual({c["tool"] for c in self.cases}, {"invoke_subagent", "Agent", "Task"})
        for branch in deny_branches:
            self.assertEqual(len({c["expected"]["reason"] for c in self.cases if c["branch"] == branch}), 1, branch)

    def test_direct_evaluator_parity_is_exact(self):
        mismatches = []
        for case in self.cases:
            got = _subagent_tier_decision(case["tool"], case["args"], case["harness"], self.rules.subagent_tier)
            if (got.action, got.rule, got.reason) != tuple(case["expected"][k] for k in ("action", "rule", "reason")):
                mismatches.append(case["id"])
        self.assertEqual(mismatches, [])

    def test_full_guardrail_path_parity_is_exact(self):
        spec = GuardrailsSpec(subagent_tier_enabled=True, rules=self.rules)
        mismatches = []
        for case in self.cases:
            got = evaluate_guardrails(payload(case["harness"], case["tool"], case["args"]),
                                      harness=case["harness"], cwd=tempfile.gettempdir(), spec=spec)
            if (got.action, got.rule, got.reason) != tuple(case["expected"][k] for k in ("action", "rule", "reason")):
                mismatches.append(case["id"])
        self.assertEqual(mismatches, [])

    def test_parity_profile_loaded_from_disk_beside_config_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "config.json").write_text(json.dumps({"guardrails": {"subagent_tier_enabled": True}}))
            (root / "guardrail_rules.toml").write_text(PARITY_RULES_TOML, encoding="utf-8")
            spec = load_config(root / "config.json").guardrails
            self.assertEqual(spec.rules.subagent_tier, self.rules.subagent_tier)
            self.assertEqual(spec.rules.source, str(root / "guardrail_rules.toml"))
            for case in self.cases[::25]:
                got = evaluate_guardrails(payload(case["harness"], case["tool"], case["args"]),
                                          harness=case["harness"], cwd=directory, spec=spec)
                self.assertEqual(got.reason, case["expected"]["reason"], case["id"])


class BoundedFailClosedTests(unittest.TestCase):
    """A broken rules file denies subagent calls only; ordinary tools keep their normal guards."""

    BROKEN = {
        "missing": None,
        "invalid_toml": "[subagent_tier.patterns\nfrontier_reason = 'x'\n",
        "invalid_regex": PARITY_RULES_TOML.replace("cheap_model = '(?i)(?:^|-)haiku(?:-|$)'", "cheap_model = '(unclosed'"),
        "missing_key": PARITY_RULES_TOML.replace('claude_fork_type = "fork"\n', ""),
        "wrong_type": PARITY_RULES_TOML.replace("invoke_subagent_require_explicit_model = true",
                                                'invoke_subagent_require_explicit_model = "yes"'),
        "missing_table": PARITY_RULES_TOML.split("[subagent_tier.messages]")[0],
        "empty_string": PARITY_RULES_TOML.replace('claude_lens_prefix = "lens"', 'claude_lens_prefix = ""'),
    }
    EXPECTED_ERROR = {"missing": "file not found", "invalid_toml": "invalid TOML",
                      "invalid_regex": "subagent_tier.patterns.cheap_model is an invalid regex",
                      "missing_key": "missing required key subagent_tier.rules.claude_fork_type",
                      "wrong_type": "subagent_tier.rules.invoke_subagent_require_explicit_model must be a boolean",
                      "missing_table": "missing table [subagent_tier.messages]",
                      "empty_string": "subagent_tier.rules.claude_lens_prefix must be a non-empty string"}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="profile-rules-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        (self.repo / ".env").write_text("FIXTURE_TOKEN=synthetic\n")
        self.config = self.root / "config.json"
        self.rules_path = self.root / "guardrail_rules.toml"

    def load(self, content, **guardrails):
        self.config.write_text(json.dumps({"guardrails": guardrails}))
        if content is None:
            self.rules_path.unlink(missing_ok=True)
        else:
            self.rules_path.write_text(content, encoding="utf-8")
        return load_config(self.config).guardrails

    def decide(self, spec, harness, name, args):
        return evaluate_guardrails(payload(harness, name, args), harness=harness, cwd=str(self.repo), spec=spec)

    def test_disabled_tier_needs_no_rules_file(self):
        for label, content in self.BROKEN.items():
            with self.subTest(label=label):
                spec = self.load(content, subagent_tier_enabled=False)
                for harness, name, args in SUBAGENT_CALLS + (("claude", "Agent", {"subagent_type": "general-purpose"}),):
                    self.assertEqual(self.decide(spec, harness, name, args).action, "allow")

    def test_broken_rules_deny_every_subagent_family_with_path_and_fix(self):
        for label, content in self.BROKEN.items():
            with self.subTest(label=label):
                spec = self.load(content, subagent_tier_enabled=True)
                self.assertIsNone(spec.rules.subagent_tier)
                for harness, name, args in SUBAGENT_CALLS:
                    decision = self.decide(spec, harness, name, args)
                    self.assertEqual((decision.action, decision.rule), ("deny", "subagent_tier"))
                    self.assertIn(str(self.rules_path), decision.reason)
                    self.assertIn(self.EXPECTED_ERROR[label], decision.reason)
                    self.assertIn("subagent_tier_enabled to false in config.json", decision.reason)

    def test_broken_rules_never_block_repairing_the_profile(self):
        for label, content in self.BROKEN.items():
            with self.subTest(label=label):
                spec = self.load(content, subagent_tier_enabled=True, secrets_enabled=True, git_enabled=True,
                                 protect_pool_panes=True)
                target = str(self.rules_path)
                ordinary = (("claude", "Read", {"file_path": target}),
                            ("claude", "Write", {"file_path": target, "content": PARITY_RULES_TOML}),
                            ("claude", "Edit", {"file_path": target, "old_string": "a", "new_string": "b"}),
                            ("claude", "Bash", {"command": "cat " + target}),
                            ("agy", "write_to_file", {"TargetFile": target, "CodeContent": "x"}),
                            ("codex", "exec_command", {"cmd": "sed -n 1,5p " + target}))
                for harness, name, args in ordinary:
                    self.assertEqual(self.decide(spec, harness, name, args).action, "allow", name)
                # The ordinary guards still run on config.json alone.
                self.assertEqual(self.decide(spec, "claude", "Bash", {"command": "cat .env"}).rule, "secrets")
                self.assertEqual(self.decide(spec, "claude", "Read", {"file_path": str(self.repo / ".env")}).rule,
                                 "secrets")
                self.assertEqual(self.decide(spec, "claude", "Bash", {"command": "herdr pane close --current"}).reason,
                                 DEFAULT_POOL_PANE_REASON)

    def test_spec_without_loaded_rules_denies_subagents_only(self):
        spec = GuardrailsSpec(subagent_tier_enabled=True, secrets_enabled=True)
        for harness, name, args in SUBAGENT_CALLS:
            decision = self.decide(spec, harness, name, args)
            self.assertEqual((decision.action, decision.rule), ("deny", "subagent_tier"))
            self.assertIn("guardrail_rules.toml", decision.reason)
        self.assertEqual(self.decide(spec, "claude", "Write", {"file_path": str(self.rules_path)}).action, "allow")
        self.assertEqual(evaluate_subagent_tier(payload("claude", "Bash", {"command": "ls"}), harness="claude"),
                         evaluate_subagent_tier(payload("claude", "Bash", {"command": "ls"}), harness="claude",
                                                rules=parity_rules()))

    def test_unknown_tables_and_keys_never_lock_out(self):
        future = (PARITY_RULES_TOML
                  + "\n[role_boundaries]\nenabled = true\n\n[future_feature]\nlevel = 3\n"
                  + "\n[subagent_tier.future_table]\nx = 1\n")
        future = future.replace("[subagent_tier.rules]\n", "[subagent_tier.rules]\nnew_rule = [\"x\"]\nenabled = false\n")
        future = future.replace("[pool_panes]\n", "[pool_panes]\nenabled = true\n")
        spec = self.load(future, subagent_tier_enabled=True)
        self.assertEqual(spec.rules.error, "")
        self.assertEqual(spec.rules.subagent_tier, parity_rules().subagent_tier)
        notes = "\n".join(spec.rules.diagnostics)
        for name in ("table [role_boundaries]", "table [future_feature]", "table [subagent_tier.future_table]",
                     "key subagent_tier.rules.new_rule", "key subagent_tier.rules.enabled", "key pool_panes.enabled"):
            self.assertIn(name, notes)
        self.assertEqual(notes.count("config.json is the only on/off authority"), 2)
        self.assertEqual(self.decide(spec, "claude", "Agent", {"subagent_type": "reader-x"}).action, "allow")
        self.assertEqual(self.decide(spec, "claude", "Agent", {"subagent_type": "general-purpose"}).action, "deny")


class DefaultSwitchTests(unittest.TestCase):
    """config.json is the only switch: off by default needs no file; on without a file denies subagents only."""

    def test_default_off_allows_and_switch_on_without_file_denies_subagents_only(self):
        self.assertIs(GuardrailsSpec().subagent_tier_enabled, False)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "config.json"
            config.write_text("{}")
            spec = load_config(config).guardrails
            self.assertIs(spec.subagent_tier_enabled, False)
            self.assertIsNone(spec.rules.subagent_tier)  # no guardrail_rules.toml exists
            for harness, name, args in SUBAGENT_CALLS + (("claude", "Agent", {"subagent_type": "general-purpose"}),):
                got = evaluate_guardrails(payload(harness, name, args), harness=harness, cwd=directory, spec=spec)
                self.assertEqual(got.action, "allow")
            config.write_text(json.dumps({"guardrails": {"subagent_tier_enabled": True}}))
            spec = load_config(config).guardrails
            for harness, name, args in SUBAGENT_CALLS:
                got = evaluate_guardrails(payload(harness, name, args), harness=harness, cwd=directory, spec=spec)
                self.assertEqual((got.action, got.rule), ("deny", "subagent_tier"))
            for harness, name, args in (("claude", "Write", {"file_path": str(root / "guardrail_rules.toml")}),
                                        ("claude", "Bash", {"command": "ls"}),
                                        ("claude", "Read", {"file_path": str(config)})):
                got = evaluate_guardrails(payload(harness, name, args), harness=harness, cwd=directory, spec=spec)
                self.assertEqual(got.action, "allow")


class DelegationHintTests(unittest.TestCase):
    """routing_policy no longer self-checks; every native hint it renders must pass the parity profile."""

    def test_every_native_delegation_hint_passes_the_parity_rules(self):
        spec = GuardrailsSpec(subagent_tier_enabled=True, rules=parity_rules())
        checked = 0
        for harness in ("claude", "agy"):
            for task_class in VALID_DELEGATION_CLASSES:
                for scope in ({}, {"files": 15}, {"max_loc": 1500}):
                    hint = resolve_delegation(task_class, harness=harness, **scope).command_hint
                    if not hint.startswith(("Agent(", "invoke_subagent(")):
                        continue
                    call = ast.parse(hint[:hint.index(")") + 1], mode="eval").body
                    args = {kw.arg: ast.literal_eval(kw.value) for kw in call.keywords}
                    with self.subTest(harness=harness, task_class=task_class, scope=scope, hint=hint):
                        got = evaluate_guardrails(payload(harness, call.func.id, args), harness=harness,
                                                  cwd=tempfile.gettempdir(), spec=spec)
                        self.assertEqual(got.action, "allow", got.reason)
                        checked += 1
        self.assertGreaterEqual(checked, 2 * len(VALID_DELEGATION_CLASSES) - 2)

    def test_hints_render_without_any_profile_rules(self):
        for harness in ("claude", "agy"):
            self.assertTrue(resolve_delegation("research", harness=harness).command_hint)


class ProfileSeparationTests(unittest.TestCase):
    """Behaviour comes from the profile file, so another profile gets other rules with the same code."""

    def test_another_profile_changes_outcomes_and_messages(self):
        other = tomllib.loads(PARITY_RULES_TOML)
        tier = other["subagent_tier"]
        tier["patterns"].update(frontier_model="(?i)^big-", cheap_model="(?i)^small-", malformed_model="^never$",
                                frontier_reason="WHY-BIG:\\s*\\S")
        tier["rules"].update(invoke_subagent_exempt_types=["renderer"], claude_frontier_exempt_prefixes=[],
                             claude_lens_prefix="checker")
        tier["messages"].update(frontier_reason_required="Big workers need WHY-BIG.", routine_lens="Checkers stay small.")
        other["pool_panes"]["deny_reason"] = "Keep the shared slots open."
        rules = parse_guardrail_rules(other, "other_profile.toml")
        spec = GuardrailsSpec(subagent_tier_enabled=True, protect_pool_panes=True, rules=rules)

        def decide(name, args, harness="claude"):
            return evaluate_guardrails(payload(harness, name, args), harness=harness, cwd=tempfile.gettempdir(),
                                       spec=spec)

        self.assertEqual(decide("Agent", {"model": "big-1"}).reason, "Big workers need WHY-BIG.")
        self.assertEqual(decide("Agent", {"model": "big-1", "prompt": "WHY-BIG: depth"}).action, "allow")
        self.assertEqual(decide("Agent", {"subagent_type": "designer-x", "model": "big-1"}).action, "deny")
        self.assertEqual(decide("Agent", {"model": "opus"}).action, "allow")  # not a frontier model in this profile
        self.assertEqual(decide("Agent", {"subagent_type": "checker-a", "model": "mid",
                                          "description": "read files"}).reason, "Checkers stay small.")
        self.assertEqual(decide("Agent", {"subagent_type": "checker-a", "model": "small-1",
                                          "description": "read files"}).action, "allow")
        self.assertEqual(decide("invoke_subagent", {"TypeName": "renderer"}, "agy").action, "allow")
        self.assertEqual(decide("invoke_subagent", {"TypeName": "image-generator"}, "agy").rule, "subagent_tier")
        self.assertEqual(decide("Bash", {"command": "herdr pane close --current"}).reason, "Keep the shared slots open.")

    def test_pool_pane_reason_falls_back_to_neutral_core_text(self):
        self.assertEqual(DEFAULT_POOL_PANE_REASON,
                         "Do not close executor pool panes. Release the slot with 'pitloop clean <task_id>' instead.")
        for rules in (None, GuardrailRulesSpec(),
                      parse_guardrail_rules({"pool_panes": {"deny_reason": 3}}, "bad.toml"),
                      load_guardrail_rules(Path(tempfile.gettempdir()) / "absent-profile-dir")):
            with self.subTest(rules=rules):
                spec = GuardrailsSpec(protect_pool_panes=True, rules=rules)
                decision = evaluate_guardrails(payload("claude", "Bash", {"command": "herdr pane close --current"}),
                                               harness="claude", cwd=tempfile.gettempdir(), spec=spec)
                self.assertEqual((decision.rule, decision.reason), ("pool_pane_protect", DEFAULT_POOL_PANE_REASON))

    def test_core_guardrails_source_names_no_vendor_model_or_tag(self):
        source = GUARDRAILS_SOURCE.read_text(encoding="utf-8")
        # The only survivor is the harness id that picks the hook response shape (not a rule).
        source = source.replace('if harness == "claude":', "")
        banned = ("opus", "sonnet", "haiku", "fable", "flash_lite", "flash", "pro", "claude", "OPUS-REASON",
                  "FRONTIER-REASON", "SONNET-REASON", "PRO-REASON", "Ghostty", "designer", "lens", "image-generator")
        found = {word for word in banned
                 if re.search(r"(?<![A-Za-z0-9_])" + re.escape(word) + r"(?![A-Za-z0-9_])", source, re.I)}
        self.assertEqual(found, set())
        # Remaining substrings are only the planner-named TOML rule keys (claude_* fields), never values.
        fields = set(re.findall(r"\brule\.(claude_[a-z_]+)", source))
        self.assertEqual(len(re.findall("claude", source, re.I)), len(re.findall(r"\brule\.claude_", source)))
        self.assertEqual(fields, {"claude_frontier_exempt_prefixes", "claude_fork_type", "claude_inheriting_types",
                                  "claude_explore_type", "claude_general_types", "claude_lens_prefix"})
        for family in ("invoke_subagent", "TypeName", "subagent_type"):
            self.assertIn(family, source)  # generic harness tool and field names stay in code


if __name__ == "__main__":
    unittest.main()
