"""Hermetic checks for the synthetic example profiles under examples/profiles/.

Every example must load cleanly through the real loaders, stay free of private details, and the
fleet rules must reproduce the recorded subagent tier decisions exactly.
"""

from __future__ import annotations

import json
import os
import re
import tomllib
import unittest
from pathlib import Path

from ocx.config import load_guardrail_rules, load_workflow_policy
from ocx.guardrails import _subagent_tier_decision
from ocx.profile_models import load_model_overrides

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples" / "profiles"
ORACLE = ROOT / "tests" / "fixtures" / "subagent_tier_parity_oracle.json"
PROFILES = ("solo", "fleet")
EXPECTED_FILES = {
    "solo": {"profile.toml", "models.toml", "guardrail_rules.toml", "workflow.toml"},
    "fleet": {"profile.toml", "models.toml", "topology.toml", "guardrail_rules.toml", "workflow.toml"},
}
FORBIDDEN_LITERALS = ("/Users/", "/home/", "w1:p2H", "w1:p4F", "w2:pH")
FORBIDDEN_PATTERNS = (
    re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b"),  # email addresses
    re.compile(r"\b(?:sk|ghp|gho|xox[bp])[-_][A-Za-z0-9_-]{8,}"),  # token shapes
    re.compile(r"\bruling-[0-9a-f]{8}\b"),  # ruling hashes
    re.compile(r"\bv\d+-s\d+\b"),  # packet labels
    re.compile(r"\b[wW]\d+:[pP][0-9A-Za-z]+\b"),  # pane IDs
)


def example_files() -> list[Path]:
    return sorted(path for name in PROFILES for path in (EXAMPLES / name).glob("*.toml"))


def optional_private_terms() -> list[str]:
    """Terms from a local denylist file, when the caller supplies one. Public CI supplies none."""
    configured = os.environ.get("PITLOOP_COUPLING_DENYLIST_FILE", "").strip()
    if not configured or not Path(configured).is_file():
        return []
    lines = Path(configured).read_text(encoding="utf-8").splitlines()
    return [line.strip().lower() for line in lines if line.strip() and not line.lstrip().startswith("#")]


class ExampleLayoutTests(unittest.TestCase):
    def test_each_example_has_exactly_the_expected_files(self):
        for name in PROFILES:
            with self.subTest(profile=name):
                found = {path.name for path in (EXAMPLES / name).iterdir()}
                self.assertEqual(found, EXPECTED_FILES[name])

    def test_every_file_parses_as_toml(self):
        for path in example_files():
            with self.subTest(path=path.name):
                tomllib.loads(path.read_text(encoding="utf-8"))

    def test_models_files_load_through_the_real_loader(self):
        for name in PROFILES:
            with self.subTest(profile=name):
                overrides = load_model_overrides(EXAMPLES / name / "models.toml")
                self.assertIn("tool-a", overrides.tiers)
                self.assertEqual(set(overrides.tiers["tool-a"]), {"default", "cheap", "standard", "frontier"})


class ExampleLoaderTests(unittest.TestCase):
    def test_guardrail_rules_load_with_no_error_and_no_diagnostics(self):
        for name in PROFILES:
            with self.subTest(profile=name):
                rules = load_guardrail_rules(EXAMPLES / name / "guardrail_rules.toml")
                self.assertEqual(rules.error, "")
                self.assertEqual(rules.diagnostics, ())
                self.assertIsNotNone(rules.subagent_tier)

    def test_workflow_policy_loads_with_no_diagnostics(self):
        for name in PROFILES:
            with self.subTest(profile=name):
                policy = load_workflow_policy(EXAMPLES / name / "workflow.toml")
                self.assertEqual(policy.diagnostics, ())
                self.assertTrue(policy.source.endswith("workflow.toml"))
                self.assertTrue(policy.rollover.request_handoff_template)
                self.assertTrue(policy.arch_sync.status_filename)

    def test_live_files_have_no_enabled_switch(self):
        for name in PROFILES:
            for filename in ("guardrail_rules.toml", "workflow.toml"):
                with self.subTest(profile=name, file=filename):
                    text = (EXAMPLES / name / filename).read_text(encoding="utf-8")
                    self.assertIsNone(re.search(r"^\s*enabled\s*=", text, re.M))


class FleetParityTests(unittest.TestCase):
    """The fleet rules give the same (action, rule, reason) as every recorded oracle case."""

    @classmethod
    def setUpClass(cls):
        cls.cases = json.loads(ORACLE.read_text(encoding="utf-8"))["cases"]
        cls.rules = load_guardrail_rules(EXAMPLES / "fleet" / "guardrail_rules.toml")

    def test_oracle_has_all_cases(self):
        self.assertEqual(len(self.cases), 879)

    def test_every_oracle_case_matches(self):
        mismatches = []
        for case in self.cases:
            got = _subagent_tier_decision(case["tool"], case["args"], case["harness"], self.rules.subagent_tier)
            expected = tuple(case["expected"][key] for key in ("action", "rule", "reason"))
            if (got.action, got.rule, got.reason) != expected:
                mismatches.append(case["id"])
        self.assertEqual(mismatches, [])


class ExampleHygieneTests(unittest.TestCase):
    def test_no_home_paths_pane_ids_or_private_shapes(self):
        for path in example_files():
            text = path.read_text(encoding="utf-8")
            with self.subTest(path=f"{path.parent.name}/{path.name}"):
                for literal in FORBIDDEN_LITERALS:
                    self.assertNotIn(literal, text)
                for pattern in FORBIDDEN_PATTERNS:
                    self.assertIsNone(pattern.search(text), pattern.pattern)

    def test_no_terms_from_a_local_denylist(self):
        terms = optional_private_terms()
        for path in example_files():
            lowered = path.read_text(encoding="utf-8").lower()
            with self.subTest(path=f"{path.parent.name}/{path.name}"):
                for term in terms:
                    self.assertNotIn(term, lowered)


if __name__ == "__main__":
    unittest.main()
