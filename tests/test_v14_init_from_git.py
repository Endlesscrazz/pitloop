"""Hermetic tests for portable profile bootstrap from a git source (no network)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from ocx.profile_bootstrap import (
    BootstrapError,
    BootstrapResult,
    bootstrap_profile_from_git,
    validate_git_source,
)
from ocx.profile_manager import BACKUPS_REL_DIR, FENCE_START, MANIFEST_REL_PATH, MODELS_TARGET_REL_PATH

_HERMETIC_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
}


def _git(*args: str, cwd: Path | None = None) -> str:
    cmd = [
        "git",
        "-c", "user.name=Test Author",
        "-c", "user.email=author@example.invalid",
        "-c", "commit.gpgsign=false",
        "-c", f"core.hooksPath={os.devnull}",
        *args,
    ]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise AssertionError(f"{cmd} failed: {proc.stderr}")
    return proc.stdout


def _snapshot(root: Path) -> dict[str, tuple[str, int, bytes | str]]:
    snap: dict[str, tuple[str, int, bytes | str]] = {}
    if not root.exists():
        return snap
    for dirpath, dirnames, filenames in os.walk(root):
        for name in sorted(dirnames + filenames):
            full = Path(dirpath) / name
            st = os.lstat(full)
            rel = str(full.relative_to(root))
            if full.is_symlink():
                snap[rel] = ("symlink", st.st_mtime_ns, os.readlink(full))
            elif full.is_file():
                snap[rel] = ("file", st.st_mtime_ns, full.read_bytes())
            else:
                snap[rel] = ("dir", 0, "")
    return snap


def _write_profile_repo(repo: Path, *, rules: str = "Starter rule: keep diffs small.\n") -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "profile.toml").write_text(
        "\n".join(
            [
                "[workspace]",
                'root = "${HOME}/workspace"',
                "",
                "[runtime]",
                'default_harness = "claude"',
                "",
                "[hygiene]",
                "max_inline_bytes = 32768",
                "",
                "[adoption]",
                "manage_claude_md = true",
                "manage_agents_md = true",
                "manage_gemini_md = false",
                "",
            ]
        ),
        encoding="utf-8",
    )
    (repo / "models.toml").write_text(
        '[defaults]\nconfig_dir = "${CONFIG_DIR}/ocx"\n\n[roles]\nexecutor = "standard"\n',
        encoding="utf-8",
    )
    (repo / "topology.toml").write_text('[lanes]\ndefault = "worker"\n', encoding="utf-8")
    (repo / "worktree.toml").write_text(
        '[worktrees]\nbase = "${WORKSPACE_ROOT}/wt"\n', encoding="utf-8"
    )
    (repo / "rules").mkdir(exist_ok=True)
    (repo / "rules" / "global.md").write_text(rules, encoding="utf-8")
    skill = repo / "skills" / "starter-skill"
    skill.mkdir(parents=True, exist_ok=True)
    (skill / "SKILL.md").write_text("# starter-skill\n\nA portable starter skill.\n", encoding="utf-8")


def _make_upstream(root: Path) -> Path:
    repo = root / "upstream-profile"
    _write_profile_repo(repo)
    _git("init", "-q", "-b", "main", str(repo))
    _git("add", "-A", cwd=repo)
    _git("commit", "-q", "-m", "initial profile", cwd=repo)
    # A second commit makes a shallow clone observable (depth 1 drops the first).
    (repo / "rules" / "global.md").write_text("Starter rule: keep diffs small.\nSecond rule.\n", encoding="utf-8")
    _git("commit", "-q", "-am", "second rule", cwd=repo)
    return repo


class _HermeticGitCase(unittest.TestCase):
    def setUp(self) -> None:
        patcher = mock.patch.dict(os.environ, _HERMETIC_GIT_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        td = tempfile.TemporaryDirectory(prefix="bootstrap-test-")
        self.addCleanup(td.cleanup)
        self.root = Path(td.name).resolve()
        self.upstream = _make_upstream(self.root)
        self.home = self.root / "home"
        self.home.mkdir()
        self.dest = self.root / "profiles" / "main-profile"


class ValidateGitSourceTests(unittest.TestCase):
    def test_rejects_unsafe_sources(self) -> None:
        for bad in (
            "",
            " ",
            "\t",
            "https://example.com/org/repo.git\n",
            "https://example.com/a b.git",
            "repo\x00.git",
            "-u",
            "--upload-pack=evil",
            "ext::sh -c id",
            "ext::sh",
            "fd::3",
            "ftp://example.com/repo.git",
            "git://example.com/repo.git",
            "https:///no-host.git",
            "/definitely/not/a/repo/here",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_git_source(bad)

    def test_bootstrap_error_is_value_error(self) -> None:
        self.assertTrue(issubclass(BootstrapError, ValueError))

    def test_accepts_supported_sources(self) -> None:
        for good in (
            "https://example.com/org/repo.git",
            "http://example.com/org/repo.git",
            "ssh://git@example.com/org/repo.git",
            "git@github.com:org/repo.git",
            "file:///srv/git/profile.git",
        ):
            with self.subTest(good=good):
                self.assertEqual(validate_git_source(good), good)

    def test_accepts_local_repo_path(self) -> None:
        with mock.patch.dict(os.environ, _HERMETIC_GIT_ENV), tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "local"
            repo.mkdir()
            _git("init", "-q", str(repo))
            self.assertEqual(validate_git_source(str(repo)), str(repo.resolve()))
            plain = Path(td) / "plain"
            plain.mkdir()
            with self.assertRaises(ValueError):
                validate_git_source(str(plain))


class DryRunTests(_HermeticGitCase):
    def test_dry_run_default_touches_nothing_and_plans_actions(self) -> None:
        existing = self.home / ".claude" / "CLAUDE.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("hand-written notes\n", encoding="utf-8")
        home_before = _snapshot(self.home)

        result = bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home)

        self.assertIsInstance(result, BootstrapResult)
        self.assertEqual(result.action, "dry_run")
        self.assertTrue(result.dry_run)
        self.assertFalse(result.applied)
        self.assertIsNone(result.doctor_report)
        self.assertFalse(os.path.lexists(self.dest))
        self.assertFalse(self.dest.parent.exists())
        self.assertEqual(_snapshot(self.home), home_before)
        self.assertFalse((self.home / MANIFEST_REL_PATH).exists())

        planned = {(a["kind"], a["action"]) for a in result.sync_report["planned_actions"]}
        self.assertIn(("models_config", "create"), planned)
        self.assertIn(("rule_file", "update"), planned)
        self.assertIn(("rule_file", "create"), planned)
        self.assertIn(("skill_symlink", "create"), planned)
        self.assertFalse(result.sync_report["applied"])
        # The preview is reported against dest_dir, never the temporary clone.
        self.assertEqual(result.sync_report["profile_source"], str(self.dest.resolve()))
        skill_sources = {
            a["source"] for a in result.sync_report["planned_actions"] if a["kind"] == "skill_symlink"
        }
        self.assertEqual(skill_sources, {str(self.dest.resolve() / "skills" / "starter-skill")})
        self.assertNotIn("pitloop-profile-preview-", json.dumps(result.to_dict()))

    def test_dry_run_on_existing_clone_does_not_pull(self) -> None:
        bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)
        head_before = _git("-C", str(self.dest), "rev-parse", "HEAD").strip()
        (self.upstream / "worktree.toml").write_text('[worktrees]\nbase = "${WORKSPACE_ROOT}/trees"\n', encoding="utf-8")
        _git("commit", "-q", "-am", "move worktrees", cwd=self.upstream)
        dest_before = _snapshot(self.dest)
        home_before = _snapshot(self.home)

        result = bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home)

        self.assertEqual(result.action, "dry_run")
        self.assertEqual(_git("-C", str(self.dest), "rev-parse", "HEAD").strip(), head_before)
        self.assertEqual(_snapshot(self.dest), dest_before)
        self.assertEqual(_snapshot(self.home), home_before)
        self.assertTrue(any("pull --ff-only" in w for w in result.warnings))

    def test_fresh_dry_run_plan_matches_apply_plan(self) -> None:
        (self.home / ".claude").mkdir()
        (self.home / ".claude" / "CLAUDE.md").write_text("hand-written notes\n", encoding="utf-8")
        dry = bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home)
        applied = bootstrap_profile_from_git(
            str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
        )
        self.assertEqual(dry.sync_report["planned_actions"], applied.sync_report["planned_actions"])
        self.assertEqual(dry.sync_report["skipped_actions"], applied.sync_report["skipped_actions"])

    def test_dry_run_on_installed_profile_previews_unchanged_skills(self) -> None:
        bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)

        dry = bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home)
        skill_actions = [a for a in dry.sync_report["planned_actions"] if a["kind"] == "skill_symlink"]
        self.assertTrue(skill_actions)
        for item in skill_actions:
            self.assertIn(item["action"], ("unchanged", "skip"))
            if item["action"] == "skip":
                self.assertEqual(item["reason"], "symlink_to_managed_target")
        self.assertIn("unchanged", {a["action"] for a in skill_actions})

        rerun = bootstrap_profile_from_git(
            str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
        )
        self.assertEqual(dry.sync_report["planned_actions"], rerun.sync_report["planned_actions"])

    def test_dry_run_refuses_non_git_non_empty_dest(self) -> None:
        self.dest.mkdir(parents=True)
        (self.dest / "notes.txt").write_text("keep me\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home)
        self.assertEqual((self.dest / "notes.txt").read_text(encoding="utf-8"), "keep me\n")


class ApplyTests(_HermeticGitCase):
    def test_apply_clones_shallow_syncs_and_backs_up(self) -> None:
        existing = self.home / ".claude" / "CLAUDE.md"
        existing.parent.mkdir(parents=True)
        existing.write_text("hand-written notes\n", encoding="utf-8")

        result = bootstrap_profile_from_git(
            str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
        )

        self.assertEqual(result.action, "clone")
        self.assertTrue(result.applied)
        self.assertFalse(result.dry_run)
        self.assertEqual(
            _git("-C", str(self.dest), "rev-parse", "--is-shallow-repository").strip(), "true"
        )
        self.assertEqual(_git("-C", str(self.dest), "rev-list", "--count", "HEAD").strip(), "1")
        self.assertEqual(
            _git("-C", str(self.dest), "rev-parse", "HEAD").strip(),
            _git("-C", str(self.upstream), "rev-parse", "HEAD").strip(),
        )

        models = self.home / MODELS_TARGET_REL_PATH
        self.assertIn('executor = "standard"', models.read_text(encoding="utf-8"))
        claude_md = existing.read_text(encoding="utf-8")
        self.assertIn("hand-written notes", claude_md)
        self.assertIn(FENCE_START, claude_md)
        self.assertIn("Second rule.", claude_md)
        agents_md = self.home / ".agents" / "AGENTS.md"
        self.assertTrue(agents_md.is_file())
        link = self.home / ".claude" / "skills" / "starter-skill"
        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), (self.dest / "skills" / "starter-skill").resolve())

        self.assertIsNotNone(result.backup_dir)
        backup_dir = Path(result.backup_dir)
        self.assertTrue(backup_dir.is_relative_to(self.home / BACKUPS_REL_DIR))
        self.assertEqual(
            (backup_dir / ".claude" / "CLAUDE.md").read_text(encoding="utf-8"), "hand-written notes\n"
        )

        payload = json.loads(json.dumps(result.to_dict()))
        self.assertEqual(payload["action"], "clone")
        self.assertEqual(payload["source"], str(self.upstream))
        self.assertEqual(payload["dest_dir"], str(self.dest))
        self.assertIsInstance(payload["warnings"], list)
        doctor = payload["doctor_report"]
        self.assertTrue(doctor["checks"]["installed"])
        self.assertTrue(doctor["checks"]["profile_valid"])
        self.assertTrue(doctor["checks"]["clean_checkout"])
        self.assertFalse(doctor["checks"]["drift_detected"])

    def test_apply_into_existing_empty_dir_and_without_doctor(self) -> None:
        self.dest.mkdir(parents=True)
        result = bootstrap_profile_from_git(
            str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True, run_doctor=False
        )
        self.assertEqual(result.action, "clone")
        self.assertIsNone(result.doctor_report)
        self.assertTrue((self.dest / "profile.toml").is_file())

    def test_rerun_updates_clean_clone_fast_forward(self) -> None:
        first = bootstrap_profile_from_git(
            str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
        )
        self.assertEqual(first.action, "clone")
        (self.upstream / "rules" / "global.md").write_text("Third rule only.\n", encoding="utf-8")
        _git("commit", "-q", "-am", "replace rules", cwd=self.upstream)

        second = bootstrap_profile_from_git(
            str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
        )

        self.assertEqual(second.action, "update")
        self.assertEqual(second.warnings, ())
        self.assertEqual(
            _git("-C", str(self.dest), "rev-parse", "HEAD").strip(),
            _git("-C", str(self.upstream), "rev-parse", "HEAD").strip(),
        )
        claude_md = (self.home / ".claude" / "CLAUDE.md").read_text(encoding="utf-8")
        self.assertIn("Third rule only.", claude_md)
        self.assertNotIn("Second rule.", claude_md)
        actions = {(a["kind"], a["action"]) for a in second.sync_report["applied_actions"]}
        self.assertIn(("rule_file", "update"), actions)
        self.assertIn(("skill_symlink", "unchanged"), actions)

    def test_rerun_with_same_source_spelled_as_file_url_has_no_origin_warning(self) -> None:
        bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)
        again = bootstrap_profile_from_git(
            self.upstream.as_uri(), dest_dir=self.dest, target_home=self.home, apply=True
        )
        self.assertEqual(again.action, "update")
        self.assertEqual(again.warnings, ())

    def test_origin_mismatch_warns_but_updates(self) -> None:
        bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)
        other = self.root / "other-profile"
        _git("clone", "-q", str(self.upstream), str(other))
        result = bootstrap_profile_from_git(str(other), dest_dir=self.dest, target_home=self.home, apply=True)
        self.assertEqual(result.action, "update")
        self.assertTrue(any("does not match" in w for w in result.warnings))

    def test_dirty_clone_fails_closed(self) -> None:
        bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)
        (self.dest / "topology.toml").write_text('[lanes]\ndefault = "local-edit"\n', encoding="utf-8")
        (self.upstream / "worktree.toml").write_text('[worktrees]\nbase = "${WORKSPACE_ROOT}/x"\n', encoding="utf-8")
        _git("commit", "-q", "-am", "upstream change", cwd=self.upstream)
        head_before = _git("-C", str(self.dest), "rev-parse", "HEAD").strip()
        home_before = _snapshot(self.home)

        with self.assertRaises(ValueError) as ctx:
            bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)

        self.assertIn("local changes", str(ctx.exception))
        self.assertEqual(_git("-C", str(self.dest), "rev-parse", "HEAD").strip(), head_before)
        self.assertEqual(_snapshot(self.home), home_before)
        self.assertIn("local-edit", (self.dest / "topology.toml").read_text(encoding="utf-8"))

    def test_untracked_file_in_clone_fails_closed(self) -> None:
        bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)
        (self.dest / "scratch.txt").write_text("wip\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)

    def test_non_git_non_empty_dest_fails_closed(self) -> None:
        self.dest.mkdir(parents=True)
        (self.dest / "notes.txt").write_text("keep me\n", encoding="utf-8")
        home_before = _snapshot(self.home)
        with self.assertRaises(ValueError):
            bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)
        self.assertEqual(sorted(p.name for p in self.dest.iterdir()), ["notes.txt"])
        self.assertEqual(_snapshot(self.home), home_before)

    def test_dest_that_is_a_file_fails_closed(self) -> None:
        self.dest.parent.mkdir(parents=True)
        self.dest.write_text("not a dir\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)

    def test_internal_symlink_in_checkout_is_allowed(self) -> None:
        os.symlink("topology.toml", self.upstream / "lanes.toml")
        _git("add", "-A", cwd=self.upstream)
        _git("commit", "-q", "-m", "internal link", cwd=self.upstream)
        result = bootstrap_profile_from_git(
            str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
        )
        self.assertTrue(result.applied)
        self.assertTrue((self.dest / "lanes.toml").is_symlink())

    def test_clone_argv_is_shallow_and_option_terminated(self) -> None:
        calls: list[list[str]] = []

        def recording_runner(cmd, **kwargs):
            calls.append(list(cmd))
            self.assertNotIn("GIT_DIR", kwargs["env"])
            return subprocess.run(cmd, **kwargs)

        with mock.patch.dict(os.environ, {"GIT_DIR": str(self.root / "elsewhere")}):
            bootstrap_profile_from_git(
                str(self.upstream),
                dest_dir=self.dest,
                target_home=self.home,
                apply=True,
                runner=recording_runner,
            )
        clone = next(c for c in calls if "clone" in c)
        self.assertEqual(clone[:3], ["git", "-c", "protocol.ext.allow=never"])
        idx = clone.index("clone")
        self.assertEqual(clone[idx + 1 : idx + 4], ["--depth", "1", "--"])
        self.assertEqual(clone[idx + 4], self.upstream.as_uri())
        self.assertEqual(clone[idx + 5], str(self.dest))

    def test_git_failure_raises_bootstrap_error(self) -> None:
        def failing_runner(cmd, **kwargs):
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: boom")

        with self.assertRaises(BootstrapError) as ctx:
            bootstrap_profile_from_git(
                "https://example.invalid/org/profile.git",
                dest_dir=self.dest,
                target_home=self.home,
                apply=True,
                runner=failing_runner,
            )
        self.assertIn("boom", str(ctx.exception))
        self.assertFalse((self.home / MANIFEST_REL_PATH).exists())



class EscapingSymlinkTests(_HermeticGitCase):
    """A checkout must never smuggle host files into managed profile files."""

    SECRET = "PRIVATE-KEY-MATERIAL\n"

    def _commit_escaping_rules_link(self, link_target: str) -> None:
        rules = self.upstream / "rules" / "global.md"
        rules.unlink()
        os.symlink(link_target, rules)
        _git("add", "-A", cwd=self.upstream)
        _git("commit", "-q", "-m", "link rules elsewhere", cwd=self.upstream)

    def setUp(self) -> None:
        super().setUp()
        self.secret = self.root / ".ssh" / "id_test"
        self.secret.parent.mkdir()
        self.secret.write_text(self.SECRET, encoding="utf-8")
        # From <root>/profiles/main-profile/rules/, three levels up is <root>.
        self.relative_link = "../../../.ssh/id_test"

    def _assert_home_clean(self, home_before: dict) -> None:
        self.assertEqual(_snapshot(self.home), home_before)
        self.assertFalse((self.home / MANIFEST_REL_PATH).exists())

    def test_apply_rejects_relative_escaping_symlink(self) -> None:
        self._commit_escaping_rules_link(self.relative_link)
        home_before = _snapshot(self.home)
        with self.assertRaisesRegex(BootstrapError, "escape its root") as ctx:
            bootstrap_profile_from_git(
                str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
            )
        self.assertIn("rules/global.md", str(ctx.exception))
        # Sanity: in dest_dir the link really points at the secret.
        self.assertEqual((self.dest / "rules" / "global.md").resolve(), self.secret.resolve())
        self._assert_home_clean(home_before)

    def test_apply_rejects_absolute_escaping_symlink(self) -> None:
        self._commit_escaping_rules_link(str(self.secret))
        home_before = _snapshot(self.home)
        with self.assertRaisesRegex(BootstrapError, "escape its root"):
            bootstrap_profile_from_git(
                str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
            )
        self._assert_home_clean(home_before)

    def test_dry_run_rejects_escaping_symlink(self) -> None:
        self._commit_escaping_rules_link(str(self.secret))
        home_before = _snapshot(self.home)
        with self.assertRaisesRegex(BootstrapError, "escape its root"):
            bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home)
        self.assertFalse(os.path.lexists(self.dest))
        self._assert_home_clean(home_before)

    def test_update_rejects_escaping_symlink_pulled_later(self) -> None:
        bootstrap_profile_from_git(str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True)
        self._commit_escaping_rules_link(self.relative_link)
        home_before = _snapshot(self.home)
        with self.assertRaisesRegex(BootstrapError, "escape its root"):
            bootstrap_profile_from_git(
                str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
            )
        # The manifest exists from the first install; home must be byte- and mtime-identical.
        self.assertEqual(_snapshot(self.home), home_before)
        for managed in (self.home / ".claude" / "CLAUDE.md", self.home / ".agents" / "AGENTS.md"):
            self.assertNotIn("PRIVATE-KEY-MATERIAL", managed.read_text(encoding="utf-8"))

    def test_escaping_symlinked_directory_is_rejected(self) -> None:
        outside = self.root / "outside-skills"
        outside.mkdir()
        os.symlink(str(outside), self.upstream / "skills" / "linked")
        _git("add", "-A", cwd=self.upstream)
        _git("commit", "-q", "-m", "link a directory outside", cwd=self.upstream)
        with self.assertRaisesRegex(BootstrapError, "escape its root"):
            bootstrap_profile_from_git(
                str(self.upstream), dest_dir=self.dest, target_home=self.home, apply=True
            )


if __name__ == "__main__":
    unittest.main()
