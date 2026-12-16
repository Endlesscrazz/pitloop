"""Tests for portable task contracts and executor prompts."""

from dataclasses import replace
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ocx.contracts import (
    build_contract, load_contract, render_prompt, save_contract, validate_task_id, write_prompt_file,
)


class ContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.contract = build_contract(
            task_id="task-001", project="repo-alpha", repo_root="repo-alpha",
            goal="Add a small feature", allowed_paths=["src/", "tests/"],
            acceptance_cmd="python3 -m unittest discover -s tests", base_sha="abc123",
        )

    def test_valid_task_ids(self):
        for task_id in ("task-001", "A", "task_002.v1", "a" * 64, "0-start"):
            with self.subTest(task_id=task_id):
                self.assertEqual(validate_task_id(task_id), task_id)

    def test_invalid_task_ids(self):
        for task_id in ("", ".", "..", "../task", "task..001", "task/001", "task\\001",
                        "task 001", " task", "task\n", "-task", "é", "a" * 65, None, 12):
            with self.subTest(task_id=task_id):
                with self.assertRaises(ValueError):
                    validate_task_id(task_id)

    def test_defaults_and_path_normalization(self):
        self.assertEqual(self.contract.branch, "pitloop/task-001")
        self.assertEqual(self.contract.allowed_paths, ("src/", "tests/"))
        self.assertEqual(self.contract.tier, 2)
        self.assertEqual(self.contract.executor, "claude")
        payload = self.contract.to_dict()
        payload.update(repo_root=Path("repo-alpha"), worktree=Path("task-001"), branch="feature/task")
        contract = build_contract(**payload)
        self.assertEqual(contract.repo_root, "repo-alpha")
        self.assertEqual(contract.worktree, "task-001")
        self.assertEqual(contract.branch, "feature/task")

    def test_tier_and_executor_validation(self):
        for tier in (0, 4, True, 2.0, "2", None):
            with self.subTest(tier=tier), self.assertRaises(ValueError):
                build_contract(**{**self.contract.to_dict(), "tier": tier})
        for executor in ("unknown", "", None):
            with self.subTest(executor=executor), self.assertRaises(ValueError):
                build_contract(**{**self.contract.to_dict(), "executor": executor})
        for tier in (1, 2, 3):
            self.assertEqual(build_contract(**{**self.contract.to_dict(), "tier": tier}).tier, tier)
        self.assertEqual(
            build_contract(**{**self.contract.to_dict(), "executor": "codex"}).executor, "codex"
        )

    def test_required_text_and_allowed_paths_validation(self):
        for name in ("project", "goal", "repo_root", "base_ref", "branch"):
            for value in ("", "  ", 42):
                with self.subTest(name=name, value=value), self.assertRaises(ValueError):
                    build_contract(**{**self.contract.to_dict(), name: value})
        for paths in ("src/", [""], [12], 12, {"src/": True}):
            with self.subTest(paths=paths), self.assertRaises(ValueError):
                build_contract(**{**self.contract.to_dict(), "allowed_paths": paths})

    def test_json_roundtrip_and_utf8(self):
        contract = replace(self.contract, goal="Add café support")
        path = self.root / "nested" / "task-001.ocx.json"
        self.assertEqual(save_contract(contract, path), path)
        self.assertEqual(load_contract(path), contract)
        content = path.read_text(encoding="utf-8")
        self.assertIn("café", content)
        self.assertIn('\n  "task_id"', content)
        self.assertEqual(json.loads(content)["allowed_paths"], ["src/", "tests/"])
        self.assertEqual(list(path.parent.glob("*.tmp")), [])

    def test_yaml_lite_roundtrip(self):
        path = self.root / "task-001.yaml"
        path.write_text(
            "# Portable contract\n---\n"
            "task_id: task-001\nproject: repo-alpha\nrepo_root: repo-alpha\n"
            "goal: 'Add café: support' # a comment\nbase_ref: main\nbase_sha: null\n"
            "branch: feature/task\nworktree: null\nmodel: null\n"
            "tier: 3\nexecutor: codex\nallowed_paths:\n  - src/\n  - 'tests/'\n"
            'acceptance_cmd: "python3 -m unittest"\n', encoding="utf-8",
        )
        contract = load_contract(path)
        self.assertEqual(contract.goal, "Add café: support")
        self.assertEqual(contract.allowed_paths, ("src/", "tests/"))
        self.assertEqual(contract.tier, 3)
        self.assertEqual(contract.executor, "codex")
        self.assertIsNone(contract.base_sha)
        json_path = self.root / "converted.json"
        save_contract(contract, json_path)
        self.assertEqual(load_contract(json_path), contract)

    def test_yaml_lite_quotes_inline_lists_and_defaults(self):
        path = self.root / "task.yml"
        path.write_text(
            "task_id: task-001\nproject: repo-alpha\nrepo_root: repo-alpha\n"
            "goal: 'Do the team''s task # now'\nallowed_paths: []\n"
            "acceptance_cmd: python3 -c 'print(1)' # run this\n", encoding="utf-8",
        )
        contract = load_contract(path)
        self.assertEqual(contract.goal, "Do the team's task # now")
        self.assertEqual(contract.acceptance_cmd, "python3 -c 'print(1)'")
        self.assertEqual(contract.allowed_paths, ())
        self.assertEqual(contract.branch, "pitloop/task-001")

    def test_malformed_and_invalid_contracts(self):
        for content in (
            "[]", "{}", '{"task_id": "../bad"}',
            "task_id: task-001\ntask_id: task-002\n", "- orphan\n",
            "nested:\n  key: value\n", "task_id: \"unterminated\n",
            "task_id: 'unterminated\n", "invalid line\n",
        ):
            with self.subTest(content=content):
                path = self.root / "invalid.yaml"
                path.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    load_contract(path)
        path = self.root / "unknown.json"
        path.write_text(json.dumps({**self.contract.to_dict(), "unknown": True}), encoding="utf-8")
        with self.assertRaises(ValueError):
            load_contract(path)

    def test_prompt_includes_scope_and_handback(self):
        prompt = render_prompt(self.contract)
        for text in ("Task ID: task-001", "Project: repo-alpha", "Add a small feature",
                     "Base Ref: main", "Base SHA: abc123", "Allowed Paths", "`src/`",
                     "Acceptance Command", self.contract.acceptance_cmd, "Risk Tier: 2",
                     "Hand-back", "Commit", "pitloop/task-001", "acceptance checks"):
            with self.subTest(text=text):
                self.assertIn(text, prompt)

    def test_minimal_prompt_omits_optional_sections(self):
        contract = replace(self.contract, allowed_paths=(), acceptance_cmd=None, base_sha=None)
        prompt = render_prompt(contract)
        self.assertNotIn("## Allowed Paths", prompt)
        self.assertNotIn("## Acceptance Command", prompt)
        self.assertIn("Base SHA:", prompt)

    def test_atomic_contract_and_prompt_replacement(self):
        for writer, suffix in ((save_contract, ".json"), (write_prompt_file, ".md")):
            with self.subTest(writer=writer.__name__):
                path = self.root / f"task{suffix}"
                path.write_text("previous content", encoding="utf-8")
                with patch("ocx.contracts.os.replace", side_effect=OSError("replace failed")):
                    with self.assertRaises(OSError):
                        writer(self.contract, path)
                self.assertEqual(path.read_text(encoding="utf-8"), "previous content")
                self.assertEqual(list(self.root.glob("*.tmp")), [])
                self.assertEqual(writer(self.contract, path), path)
                self.assertNotEqual(path.read_text(encoding="utf-8"), "previous content")
        self.assertEqual(path.read_text(encoding="utf-8"), render_prompt(self.contract))


if __name__ == "__main__":
    unittest.main()
