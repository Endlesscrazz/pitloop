"""Workspace repair contracts exercised against real Git repositories."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from ocx.doctor import audit_and_repair_workspace
from ocx.universal_setup import setup_harnesses


class DoctorSelfHealTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.home = self.root / "home"
        self.home.mkdir()
        self.now = time.time()
        self.git("init")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "commit", "--allow-empty", "-m", "initial")

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout

    def audit(self, **kwargs):
        options = dict(home_dir=self.home, now_epoch=self.now,
                       active_git_pids_fn=lambda _: False)
        options.update(kwargs)
        return audit_and_repair_workspace([self.repo], **options)

    def lock(self, path=None, age=600):
        path = path or self.repo / ".git/index.lock"
        path.write_text("lock")
        os.utime(path, (self.now - age, self.now - age))
        return path

    def worktree(self, name):
        path = self.root / name
        self.git("worktree", "add", "-b", name, str(path))
        return path

    def hooks(self, harness="claude", text="{}"):
        targets = {"claude": ".claude/settings.json", "codex": ".codex/hooks.json",
                   "agy": ".gemini/config/hooks.json"}
        path = self.home / targets[harness]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def snapshot(self):
        return {str(p.relative_to(self.root)): (p.read_bytes(), p.stat().st_mtime_ns)
                if p.is_file() else None for p in self.root.rglob("*")}

    def test_dry_run_detects_all_issues_without_writes(self):
        self.lock()
        shutil.rmtree(self.worktree("orphan"))
        for harness in ("claude", "codex", "agy"):
            self.hooks(harness)
        before = self.snapshot()
        report = self.audit()
        self.assertEqual(before, self.snapshot())
        self.assertEqual(report["issues_found"], 5)
        self.assertEqual(report["repaired_count"], 0)
        self.assertFalse(report["healthy"])
        self.assertTrue(report["dry_run"])
        self.assertEqual({a["status"] for a in report["actions"]},
                         {"would_remove", "would_prune", "would_repair"})
        json.dumps(report)

    def test_fresh_and_future_locks_are_preserved(self):
        for age in (10, -10):
            with self.subTest(age=age):
                lock = self.lock(age=age)
                report = self.audit(apply=True)
                self.assertTrue(lock.exists())
                self.assertEqual(report["actions"][0]["status"], "skipped_fresh")
                self.assertEqual(report["actions"][0]["age_sec"], max(0, age))
                self.assertEqual(report["skipped_count"], 1)
                self.assertFalse(report["healthy"])

    def test_active_lock_is_preserved(self):
        lock = self.lock()
        report = self.audit(apply=True, active_git_pids_fn=lambda p: p == lock)
        self.assertTrue(lock.exists())
        self.assertEqual(report["actions"][0]["status"], "skipped_active")

    def test_changed_lock_is_preserved(self):
        lock = self.lock()
        def probe(path):
            path.write_text("replacement lock")
            return False
        report = self.audit(apply=True, active_git_pids_fn=probe)
        self.assertEqual(lock.read_text(), "replacement lock")
        self.assertEqual(report["actions"][0]["status"], "skipped_changed")

    def test_removes_common_and_worktree_locks_from_linked_repo(self):
        live = self.worktree("live")
        main_lock = self.lock()
        wt_lock = self.lock(self.repo / ".git/worktrees/live/index.lock")
        report = audit_and_repair_workspace([live, self.repo, self.repo],
                    home_dir=self.home, apply=True, now_epoch=self.now,
                    active_git_pids_fn=lambda _: False)
        self.assertFalse(main_lock.exists())
        self.assertFalse(wt_lock.exists())
        self.assertEqual(report["repaired_count"], 2)
        self.assertTrue(report["healthy"])

    def test_prunes_orphan_preserving_live_worktree_and_branches(self):
        orphan = self.worktree("orphan")
        live = self.worktree("live")
        (live / "user-file").write_text("keep me")
        shutil.rmtree(orphan)
        branches = self.git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads")
        report = self.audit(apply=True)
        self.assertEqual(report["actions"][0]["status"], "pruned")
        self.assertFalse((self.repo / ".git/worktrees/orphan").exists())
        self.assertTrue((self.repo / ".git/worktrees/live").is_dir())
        self.assertEqual((live / "user-file").read_text(), "keep me")
        self.assertEqual(branches, self.git("for-each-ref", "--format=%(refname) %(objectname)", "refs/heads"))
        self.assertTrue(self.audit()["healthy"])

    def test_repairs_hooks_with_backup_preserving_user_hooks(self):
        user_hook = {"hooks": [{"type": "command", "command": "echo user"}]}
        original = json.dumps({"hooks": {"Stop": [user_hook]}, "theme": "dark"})
        path = self.hooks(text=original)
        report = self.audit(apply=True, exclude_paths=["/excluded"])
        action = report["actions"][0]
        backup = Path(action["backup_path"])
        self.assertIn(".pre-pitloop-", backup.name)
        self.assertEqual(backup.read_text(), original)
        settings = json.loads(path.read_text())
        self.assertIn(user_hook, settings["hooks"]["Stop"])
        self.assertEqual(settings["theme"], "dark")
        self.assertFalse((self.home / ".codex").exists())
        self.assertFalse((self.home / ".gemini").exists())
        self.assertTrue(self.audit(exclude_paths=["/excluded"])["healthy"])

    def test_corrupt_json_fails_closed_and_other_harness_continues(self):
        for corrupt in ("{broken", "[]", "", "null"):
            with self.subTest(corrupt=corrupt):
                path = self.hooks(text=corrupt)
                self.hooks("codex")
                report = self.audit(apply=True)
                self.assertEqual(path.read_text(), corrupt)
                self.assertEqual(report["error_count"], 1)
                self.assertEqual(report["actions"][0]["status"], "error")
                self.assertEqual(report["actions"][1]["status"], "repaired")
                self.assertFalse(list(path.parent.glob("*.pre-pitloop-*")))

    def test_clean_repo_and_installed_hooks_are_healthy(self):
        setup_harnesses(home_dir=self.home, harnesses=["claude", "agy", "codex"], with_mcp=False,
                        unified=True, apply=True)
        report = self.audit()
        self.assertTrue(report["healthy"])
        self.assertEqual(report["issues_found"], 0)
        self.assertEqual(report["actions"], [])
        # Applying the repair on a healthy install must also be a no-op.
        self.assertEqual(self.audit(apply=True)["issues_found"], 0)

    def test_repair_writes_unified_handlers_without_legacy_rollover(self):
        path = self.hooks("claude")
        self.audit(apply=True)
        text = path.read_text()
        self.assertIn("hook --event pre-tool", text)
        self.assertIn("hook --event stop", text)
        self.assertNotIn("rollover handle", text)

    def test_drifted_codex_matcher_is_detected_and_repaired_without_duplicates(self):
        setup_harnesses(home_dir=self.home, harnesses=["codex"], with_mcp=False,
                        unified=True, apply=True)
        path = self.home / ".codex/hooks.json"
        healthy = json.loads(path.read_text())
        drifted = json.loads(path.read_text())
        entry = drifted["hooks"]["PreToolUse"][0]
        entry["matcher"] = "|".join(m for m in entry["matcher"].split("|") if m != "exec_command")
        self.assertNotIn("exec_command", entry["matcher"])
        path.write_text(json.dumps(drifted))
        dry = self.audit(harnesses=["codex"])
        self.assertEqual(dry["issues_found"], 1)
        self.assertEqual(dry["actions"][0]["kind"], "drifted_hooks")
        self.assertEqual(dry["actions"][0]["status"], "would_repair")
        self.assertEqual(json.loads(path.read_text()), drifted)
        self.assertFalse(list(path.parent.glob("*.pre-pitloop-*")))
        fixed = self.audit(apply=True, harnesses=["codex"])
        action = fixed["actions"][0]
        self.assertEqual(action["status"], "repaired")
        self.assertTrue(Path(action["backup_path"]).is_file())
        self.assertEqual(json.loads(Path(action["backup_path"]).read_text()), drifted)
        repaired = json.loads(path.read_text())
        self.assertIn("exec_command", repaired["hooks"]["PreToolUse"][0]["matcher"].split("|"))
        self.assertEqual(repaired, healthy)
        for event, entries in repaired["hooks"].items():
            self.assertEqual(len(entries), 1, event)
        self.assertNotIn("rollover handle", path.read_text())
        self.assertEqual(self.audit(harnesses=["codex"])["issues_found"], 0)

    def test_explicit_harness_can_be_installed_and_empty_selection_is_empty(self):
        self.assertTrue(self.audit(apply=True, harnesses=[])["healthy"])
        self.assertEqual(list(self.home.iterdir()), [])
        report = self.audit(apply=True, harnesses=["codex"])
        self.assertEqual(report["repaired_count"], 1)
        self.assertTrue((self.home / ".codex/hooks.json").is_file())

    def test_non_git_directory_is_skipped(self):
        report = audit_and_repair_workspace([self.home], repair_hooks=False)
        self.assertEqual(report["actions"][0]["status"], "skipped_non_git")
        self.assertEqual(report["skipped_count"], 1)

    def test_missing_lsof_uses_age_and_probe_errors_preserve_lock(self):
        lock = self.lock()
        with patch("ocx.doctor.shutil.which", return_value=None):
            report = self.audit(apply=True, active_git_pids_fn=None)
        self.assertEqual(report["repaired_count"], 1)
        self.lock()
        def failing_probe(_):
            raise OSError("probe failed")
        report = self.audit(apply=True, active_git_pids_fn=failing_probe)
        self.assertTrue(lock.exists())
        self.assertEqual(report["error_count"], 1)

    def test_default_probe_detects_open_lock(self):
        self.lock()
        def runner(cmd, **kwargs):
            if cmd[0] == "fake-lsof":
                return subprocess.CompletedProcess(cmd, 0, "123\n", "")
            return subprocess.run(cmd, **kwargs)
        with patch("ocx.doctor.shutil.which", return_value="fake-lsof"):
            report = self.audit(apply=True, active_git_pids_fn=None, runner=runner)
        self.assertEqual(report["actions"][0]["status"], "skipped_active")

    def test_prune_cannot_indirectly_remove_protected_lock(self):
        for active, age in ((False, 10), (True, 600)):
            with self.subTest(active=active):
                orphan = self.worktree(f"orphan-{age}")
                lock = self.lock(self.repo / f".git/worktrees/orphan-{age}/index.lock", age=age)
                shutil.rmtree(orphan)
                report = self.audit(apply=True, active_git_pids_fn=lambda _: active)
                self.assertTrue(lock.exists())
                self.assertIn("skipped_protected_lock", [a["status"] for a in report["actions"]])

    def test_prune_failure_is_reported(self):
        shutil.rmtree(self.worktree("orphan"))
        def runner(cmd, **kwargs):
            if "prune" in cmd and "--dry-run" not in cmd:
                return subprocess.CompletedProcess(cmd, 1, "", "prune failed")
            return subprocess.run(cmd, **kwargs)
        report = self.audit(apply=True, runner=runner)
        self.assertEqual(report["error_count"], 1)
        self.assertEqual(report["repaired_count"], 0)
        self.assertFalse(report["healthy"])


class HarnessDoctorCanonicalOptInTests(unittest.TestCase):
    """Canonical agents parity is opt-in; per-harness hook checks always run."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.config_dir = self.base / "config"
        self.config_dir.mkdir()
        (self.config_dir / "config.json").write_text("{}", encoding="utf-8")
        env = patch.dict(os.environ, {"HOME": str(self.home),
                                      "PITLOOP_CONFIG_PATH": str(self.config_dir / "config.json")})
        env.start()
        self.addCleanup(env.stop)
        # A runner may set its own config or profile; clear them so only this config applies.
        for key in ("OCX_CONFIG_PATH", "PITLOOP_PROFILE", "OCX_PROFILE", "XDG_CONFIG_HOME"):
            os.environ.pop(key, None)

    def doctor(self, **kwargs):
        from ocx.doctor import run_harness_doctor

        return run_harness_doctor(home_dir=self.home, harnesses=("codex", "claude"),
                                  which_fn=lambda _: None, **kwargs)

    def test_unconfigured_canonical_passes_as_opt_in_and_still_reports_hooks(self):
        report = self.doctor()
        canonical = [c for c in report["checks"] if c["harness"] == "canonical"]
        self.assertEqual(len(canonical), 1)
        self.assertTrue(canonical[0]["passed"])
        self.assertIn("opt-in", canonical[0]["detail"])
        for name in ("codex", "claude"):
            info = report["harnesses"][name]
            self.assertTrue(info["instructions_ok"], name)
            self.assertTrue(info["skills_ok"], name)
            self.assertFalse(info["hooks_ok"], name)
            self.assertTrue(info["missing_shell_tools"], name)
            self.assertTrue(info["missing_write_tools"], name)
            self.assertTrue(info["mcp_parity_ok"], name)
        self.assertIn("codex", report["capability_matrix"])
        self.assertFalse(report["healthy"])
        self.assertFalse((self.home / ".agents").exists())

    def test_configured_canonical_dir_keeps_strict_checks(self):
        canonical = self.base / "rules"
        (self.config_dir / "workflow.toml").write_text(
            f'[skills]\ncanonical_dir = "{canonical}"\n', encoding="utf-8")
        report = self.doctor()
        canonical_check = [c for c in report["checks"] if c["harness"] == "canonical"][0]
        self.assertFalse(canonical_check["passed"])
        self.assertIn(str(canonical / "AGENTS.md"), canonical_check["detail"])
        self.assertFalse(report["harnesses"]["codex"]["instructions_ok"])
        canonical.mkdir()
        (canonical / "AGENTS.md").write_text("Fixture instructions\n", encoding="utf-8")
        report = self.doctor()
        self.assertTrue([c for c in report["checks"] if c["harness"] == "canonical"][0]["passed"])
        self.assertFalse(report["harnesses"]["codex"]["instructions_ok"])

    def test_workflow_canonical_dir_expands_environment_variables(self):
        (self.config_dir / "workflow.toml").write_text(
            '[skills]\ncanonical_dir = "${HOME}/rules"\n', encoding="utf-8")
        report = self.doctor()
        canonical_check = [c for c in report["checks"] if c["harness"] == "canonical"][0]
        self.assertIn(str(self.home / "rules" / "AGENTS.md"), canonical_check["detail"])
        self.assertNotIn("${HOME}", canonical_check["detail"])

    def test_explicit_agents_dir_keeps_strict_checks(self):
        report = self.doctor(agents_dir=self.base / "explicit-missing")
        self.assertFalse([c for c in report["checks"] if c["harness"] == "canonical"][0]["passed"])


if __name__ == "__main__":
    unittest.main()
