"""Real CLI workflows in a blank home, with local Git and SQLite evidence."""

from __future__ import annotations

import json
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest

from ocx.lessons import attribute_task_lesson_catches
from ocx.state_machine import TaskStateMachine


class LearningAndOnboardingE2E(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.repo = self.root / "demo"
        self.repo.mkdir()
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        self.env = {
            "HOME": str(self.home), "PATH": "/usr/bin:/bin",
            "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
            "XDG_DATA_HOME": str(self.home / "data"),
            "XDG_CONFIG_HOME": str(self.home / "config"),
            "XDG_CACHE_HOME": str(self.home / "cache"),
            "OCX_DB_PATH": str(self.db), "OCX_STATE_PATH": str(self.state),
            "OCX_DIAGNOSTICS_PATH": str(self.root / "diagnostics.jsonl"),
            "OCX_MODELS_PATH": str(self.root / "models.toml"),
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "PITLOOP_AUTO_MW": "1",
            # Test delivery, without making the subprocess test a latency benchmark.
            "PITLOOP_AUTO_MW_BUDGET_MS": "1000",
        }
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "config", "user.name", "Test")
        self.git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "app.py").write_text("VALUE = 1\n")
        (self.repo / ".gitignore").write_text(".claude/\n__pycache__/\n")
        (self.repo / "REVIEW.md").write_text("Check correctness and test coverage.\n")
        tests = self.repo / "tests"
        tests.mkdir()
        (tests / "test_app.py").write_text(
            "import unittest\nfrom app import VALUE\n\n"
            "class ValueTests(unittest.TestCase):\n"
            "    def test_positive(self):\n        self.assertGreater(VALUE, 0)\n"
        )
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-m", "Initial app and acceptance test")

    def git(self, repo: Path, *args: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repo), *args], env=self.env,
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def cli(self, *args: str, expected: int = 0) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [sys.executable, "-m", "pitloop.cli", *args], cwd=self.repo,
            env=self.env, capture_output=True, text=True, timeout=90,
        )
        self.assertEqual(result.returncode, expected, f"{args}\n{result.stdout}\n{result.stderr}")
        return result

    def cut(self, task_id: str, *args: str) -> dict:
        result = self.cli(
            "cut", task_id, "--repo", str(self.repo), "--project", "demo",
            "--goal", "Set the demo value to 2", "--executor", "codex", "--tier", "2",
            "--allow", "app.py", "--acceptance", f"{sys.executable} -m unittest discover -s tests",
            *args, "--json",
        )
        return json.loads(result.stdout)

    def seed_lesson(self, fingerprint: str = "positive-value") -> int:
        with TaskStateMachine(self.db, self.state) as machine:
            conn = machine.connection
            cursor = conn.execute(
                "INSERT INTO lessons (repo, path_glob, category, fingerprint, summary, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, datetime('now'), datetime('now'))",
                ("demo", "app.py", "correctness", fingerprint, "Keep the demo value positive."),
            )
            conn.commit()
            return cursor.lastrowid

    def test_matched_verbatim_lessons_never_record_exposure_or_catches(self) -> None:
        lid = self.seed_lesson()
        self.cli("learn", "--approve", str(lid), "--json")
        packet = self.root / "verbatim.md"
        original = "# Exact worker instructions\nSet the demo value to 2.\n"
        packet.write_text(original)
        verbatim = self.cut("verbatim", "--prompt-file", str(packet))
        info = verbatim["auto_mw"]
        self.assertFalse(info["prompt_injected"])
        self.assertEqual(info["matched_lessons"], [str(lid)])
        self.assertEqual(info["delivered_lessons"], [])
        self.assertEqual(info["lessons"], [])
        self.assertEqual(Path(verbatim["prompt_path"]).read_text(), original)
        self.assertEqual(packet.read_text(), original)
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM task_lessons").fetchone()[0], 0)
            self.assertIsNone(conn.execute("SELECT last_triggered_at FROM lessons").fetchone()[0])
            self.assertEqual(attribute_task_lesson_catches(
                conn, project="demo", task_id="verbatim", blocker_categories=[],
            ), {"non_recurrence": [], "recurred": []})
            self.assertEqual(conn.execute("SELECT catch_count FROM lessons").fetchone()[0], 0)
        delivered = self.cut("delivered")
        self.assertTrue(delivered["auto_mw"]["prompt_injected"])
        self.assertEqual(delivered["auto_mw"]["delivered_lessons"], [str(lid)])
        self.assertIn("Keep the demo value positive.", Path(delivered["prompt_path"]).read_text())
        with closing(sqlite3.connect(self.db)) as conn:
            rows = conn.execute("SELECT task_id, lesson_id FROM task_lessons").fetchall()
            self.assertEqual(rows, [("delivered", lid)])
            self.assertIsNotNone(conn.execute("SELECT last_triggered_at FROM lessons").fetchone()[0])

    def test_absent_profile_preview_and_apply_report_template_only_files(self) -> None:
        profile = self.root / "new-profile"
        args = ("profile", "init", str(profile), "--preset", "solo", "--home", str(self.home))
        preview = self.cli(*args, "--dry-run").stdout
        self.assertIn("source create", preview)
        self.assertIn("template_only", preview)
        self.assertIn("Runtime-installed files: 0", preview)
        self.assertFalse(profile.exists())
        self.assertEqual(list(self.home.iterdir()), [])
        applied = self.cli(*args, "--apply").stdout
        self.assertIn("template_only", applied)
        self.assertIn("not compiled into runtime config", applied)
        for name in ("profile.toml", "topology.toml", "worktree.toml"):
            data = tomllib.loads((profile / name).read_text())
            self.assertTrue(data)
        manifest = tomllib.loads((profile / "profile.toml").read_text())
        self.assertTrue({"profile", "workspace", "adoption"} <= manifest.keys())
        original = (profile / "profile.toml").read_text() + "\n# User configuration\n"
        (profile / "profile.toml").write_text(original)
        self.cli(*args, "--apply")
        self.assertEqual((profile / "profile.toml").read_text(), original)
        self.cli(*args, "--apply", "--force")
        self.assertNotIn("# User configuration", (profile / "profile.toml").read_text())

    def test_blank_user_commit_verify_catchup_merge_and_clean(self) -> None:
        self.seed_lesson()
        task = self.cut("lifecycle")
        worktree = Path(task["task"]["worktree"])
        (worktree / "app.py").write_text("VALUE = 2\n")
        self.git(worktree, "add", "app.py")
        self.git(worktree, "commit", "-m", "Set demo value to 2")
        verified = json.loads(self.cli("verify", "lifecycle", "--json").stdout)
        self.assertEqual(verified["task"]["state"], "verifying")
        status = self.cli("status").stdout
        self.assertIn("awaiting_review", status)
        self.assertIn("pitloop review lifecycle", status)
        self.assertNotIn("ocx2", status)
        status_json = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(status_json["awaiting_review_count"], 1)
        self.assertEqual(status_json["counts"], {
            "needs_you": 0, "ready_to_merge": 0, "running": 0, "failed": 0,
        })
        self.assertEqual(status_json["tasks"][0]["lifecycle_state"], "verifying")
        self.assertEqual(status_json["tasks"][0]["state"], "running")
        visual = self.root / "catchup.html"
        catchup = self.cli("catchup", "--visual", str(visual)).stdout
        self.assertIn("PITLOOP CATCH-UP", catchup)
        self.assertIn("awaiting_review (1)", catchup)
        self.assertIn("pitloop review lifecycle", catchup)
        self.assertIn("1 proposed lesson(s)", catchup)
        self.assertIn("pitloop learn --list --status proposed", catchup)
        self.assertNotIn("ocx2", catchup)
        self.assertNotIn("OCX", visual.read_text())
        self.assertIn("awaiting_review", visual.read_text())
        catchup_json = json.loads(self.cli("catchup", "--json").stdout)
        self.assertEqual(catchup_json["wave_pulse"][0]["running"], 0)
        self.assertEqual(catchup_json["wave_pulse"][0]["awaiting_review"], 1)
        self.assertEqual(catchup_json["proposed_lessons"], 1)
        self.assertEqual(catchup_json["awaiting_review"][0]["task_id"], "lifecycle")
        self.git(self.repo, "merge", "--no-ff", "pitloop/lifecycle", "-m", "Merge lifecycle")
        self.cli("clean", "lifecycle", "--into", "main")
        self.assertFalse(worktree.exists())
        self.assertEqual(self.git(self.repo, "status", "--porcelain"), "")

    def test_profile_runtime_files_are_installed_separately_from_templates(self) -> None:
        profile = self.root / "runtime-profile"
        self.cli("profile", "init", str(profile), "--preset", "team", "--apply")
        manifest = profile / "profile.toml"
        manifest.write_text(manifest.read_text().replace("manage_agents_md = false", "manage_agents_md = true"))
        (profile / "models.toml").write_text('[profiles.standard]\nmodel = "demo-model"\n')
        (profile / "rules").mkdir()
        (profile / "rules" / "global.md").write_text("Run the acceptance checks before hand-back.\n")
        skill = profile / "skills" / "demo-skill"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("# Demo skill\nCheck the task scope.\n")
        result = json.loads(self.cli("profile", "sync", "--apply", "--json").stdout)
        self.assertIn("topology.toml", result["template_only"])
        self.assertEqual({item["kind"] for item in result["runtime_files"]},
                         {"models_config", "rule_file", "skill_symlink"})
        installed_models = self.home / ".config" / "ocx" / "models.toml"
        self.assertEqual(installed_models.read_text(), (profile / "models.toml").read_text())
        self.assertIn("Run the acceptance checks", (self.home / ".agents" / "AGENTS.md").read_text())
        self.assertTrue((self.home / ".agents" / "skills" / "demo-skill").is_symlink())
        output = self.cli("profile", "sync").stdout
        self.assertIn("Runtime-installed files:", output)
        self.assertIn("template_only", output)

    def test_headless_doctor_separates_core_and_optional_integrations(self) -> None:
        # PATH excludes Homebrew and the user's binaries, including Herdr.
        doctor = self.cli("doctor", expected=1).stdout
        self.assertIn("Core headless workflow [READY]", doctor)
        self.assertIn("Optional multi-harness / Herdr UI integrations", doctor)
        self.assertIn("local_db", doctor)
        self.assertIn("local_config", doctor)
        report = json.loads(self.cli("doctor", "--json", expected=1).stdout)
        self.assertTrue(report["headless_ready"])
        self.assertFalse(report["optional_integrations_healthy"])
        headless = self.cli("doctor", "--headless").stdout
        self.assertIn("Core headless workflow [READY]", headless)
        report = json.loads(self.cli("doctor", "--headless", "--json").stdout)
        self.assertTrue(report["headless_ready"])
        self.assertFalse(report["healthy"])
        self.assertFalse(report["optional_integrations_healthy"])

    def test_empty_learning_hints_preserve_json(self) -> None:
        for args, key in ((["--list"], "lessons"), (["--mine"], "proposals"),
                          (["--match"], "matches"), (["--prune"], "prune_candidates")):
            with self.subTest(args=args):
                self.assertIn("Next:", self.cli("learn", *args).stdout)
                payload = json.loads(self.cli("learn", *args, "--json").stdout)
                self.assertEqual(payload[key], [])

    def test_doctor_reports_corrupt_core_database(self) -> None:
        self.db.write_text("not a SQLite database")
        for flags in ([], ["--headless"]):
            with self.subTest(flags=flags):
                report = json.loads(self.cli("doctor", *flags, "--json", expected=1).stdout)
                self.assertFalse(report["headless_ready"])
                check = next(item for item in report["core_checks"] if item["check"] == "local_db")
                self.assertFalse(check["passed"])


if __name__ == "__main__":
    unittest.main()
