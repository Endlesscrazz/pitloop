"""Hermetic unit and CLI tests for the adopt-first OCX Profile Manager."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest

from ocx import cli
from ocx.profile_manager import (
    BACKUPS_REL_DIR,
    FENCE_END,
    FENCE_START,
    MANIFEST_REL_PATH,
    PLANNER_GUARDRAILS,
    MODELS_TARGET_REL_PATH,
    ProfileError,
    ProfileSafetyError,
    ProfileValidationError,
    _assert_safe_target_path,
    apply_fenced_block,
    eject_profile,
    expand_path_tokens,
    init_profile,
    profile_status,
    sync_profile,
    validate_profile_dir,
    with_planner_guardrails,
)


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, bytes | str]]:
    """Capture every file and symlink under root as {rel: (kind, mtime_ns, content_or_target)}."""
    snap: dict[str, tuple[str, int, bytes | str]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames.sort()
        for name in sorted(dirnames):
            full = Path(dirpath) / name
            if full.is_symlink():
                st = os.lstat(full)
                snap[str(full.relative_to(root))] = ("symlink", st.st_mtime_ns, os.readlink(full))
        for name in sorted(filenames):
            full = Path(dirpath) / name
            st = os.lstat(full)
            if full.is_symlink():
                snap[str(full.relative_to(root))] = ("symlink", st.st_mtime_ns, os.readlink(full))
            else:
                snap[str(full.relative_to(root))] = ("file", st.st_mtime_ns, full.read_bytes())
    return snap


def _build_valid_profile(
    profile_dir: Path,
    *,
    manage_claude_md: bool = True,
    manage_agents_md: bool = True,
    manage_gemini_md: bool = False,
    rules_body: str = "Workspace root: ${WORKSPACE_ROOT}\nCache: ${CACHE_DIR}\nConfig: ${CONFIG_DIR}\n",
    include_models: bool = True,
    include_optional_tomls: bool = True,
    include_contexts: bool = True,
    skills: tuple[str, ...] = ("portable-skill", "existing-skill"),
) -> Path:
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "profile.toml").write_text(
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
                f"manage_claude_md = {'true' if manage_claude_md else 'false'}",
                f"manage_agents_md = {'true' if manage_agents_md else 'false'}",
                f"manage_gemini_md = {'true' if manage_gemini_md else 'false'}",
                "",
            ]
        ),
        encoding="utf-8",
    )
    if include_models:
        (profile_dir / "models.toml").write_text(
            "\n".join(
                [
                    "[defaults]",
                    'cache_dir = "${CACHE_DIR}/ocx-models"',
                    'config_dir = "${CONFIG_DIR}/ocx"',
                    "",
                    "[profiles.fast]",
                    'model = "fast-model-v1"',
                    "",
                ]
            ),
            encoding="utf-8",
        )
    if include_optional_tomls:
        (profile_dir / "topology.toml").write_text(
            '[lanes]\ndefault = "worker"\n',
            encoding="utf-8",
        )
        (profile_dir / "guardrails.toml").write_text(
            "[safety]\nfail_closed = true\n",
            encoding="utf-8",
        )
        (profile_dir / "worktree.toml").write_text(
            '[worktrees]\nbase = "${WORKSPACE_ROOT}/wt"\n',
            encoding="utf-8",
        )
    if include_contexts:
        ctx_dir = profile_dir / "contexts"
        ctx_dir.mkdir(parents=True, exist_ok=True)
        (ctx_dir / "personal.toml").write_text(
            'tree_root = "${WORKSPACE_ROOT}/personal"\nscope = "personal"\nisolated = true\n',
            encoding="utf-8",
        )
        (ctx_dir / "work.toml").write_text(
            'tree_root = "${HOME}/work-tree"\nscope = "work"\nisolated = true\n',
            encoding="utf-8",
        )
    rules_dir = profile_dir / "rules"
    rules_dir.mkdir(parents=True, exist_ok=True)
    (rules_dir / "global.md").write_text(rules_body, encoding="utf-8")

    for skill_name in skills:
        sdir = profile_dir / "skills" / skill_name
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "SKILL.md").write_text(
            f"# {skill_name}\n\nPortable skill stored under ${{HOME}}.\n",
            encoding="utf-8",
        )
    return profile_dir


def _seed_preexisting_home(home_dir: Path) -> dict[str, Path]:
    """Create a realistic pre-populated fake $HOME with hand-written files and protected plugins."""
    claude_dir = home_dir / ".claude"
    claude_dir.mkdir(parents=True, exist_ok=True)

    claude_md = claude_dir / "CLAUDE.md"
    claude_md.write_text("# Hand-written Claude rules\n\nDo not delete my custom note.\n", encoding="utf-8")

    settings_json = claude_dir / "settings.json"
    settings_json.write_text('{"theme": "dark", "custom": true}\n', encoding="utf-8")

    pinned_plugin_file = claude_dir / "plugins" / "pinned-kit" / "plugin.json"
    pinned_plugin_file.parent.mkdir(parents=True, exist_ok=True)
    pinned_plugin_file.write_text('{"pinned": true, "version": "1.0.0"}\n', encoding="utf-8")

    unowned_agents_skill = home_dir / ".agents" / "skills" / "existing-skill" / "SKILL.md"
    unowned_agents_skill.parent.mkdir(parents=True, exist_ok=True)
    unowned_agents_skill.write_text("# Local user-owned skill\n", encoding="utf-8")

    unowned_claude_skill = claude_dir / "skills" / "existing-skill" / "SKILL.md"
    unowned_claude_skill.parent.mkdir(parents=True, exist_ok=True)
    unowned_claude_skill.write_text("# Local claude user-owned skill\n", encoding="utf-8")

    return {
        "claude_md": claude_md,
        "settings_json": settings_json,
        "pinned_plugin_file": pinned_plugin_file,
        "unowned_agents_skill": unowned_agents_skill,
        "unowned_claude_skill": unowned_claude_skill,
    }


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = cli.main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class ProfileManagerTests(unittest.TestCase):
    def test_expand_path_tokens_uses_target_home_never_host_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = (Path(tmp) / "sandbox-home").resolve()
            fake_home.mkdir()
            expanded = expand_path_tokens(
                "H=${HOME}|C=${CONFIG_DIR}|K=${CACHE_DIR}|W=${WORKSPACE_ROOT}",
                home_dir=fake_home,
                workspace_root="${HOME}/dev",
            )
            self.assertEqual(
                expanded,
                f"H={fake_home}|C={fake_home / '.config'}|K={fake_home / '.cache'}|W={fake_home / 'dev'}",
            )
            if str(Path.home().resolve()) != str(fake_home):
                self.assertNotIn(str(Path.home().resolve()), expanded)

    def test_dry_run_default_writes_zero_files_and_preserves_mtimes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = _build_valid_profile(root / "profile")
            fake_home = root / "home"
            _seed_preexisting_home(fake_home)
            before = _snapshot_tree(fake_home)

            result = init_profile(profile_dir, home_dir=fake_home)

            after = _snapshot_tree(fake_home)
            self.assertFalse(result["applied"])
            self.assertTrue(result["dry_run"])
            self.assertTrue(result["validation"]["valid"])
            self.assertGreater(len(result["planned_actions"]), 0)
            self.assertEqual(result["applied_actions"], [])
            self.assertEqual(before, after)
            self.assertFalse((fake_home / MANIFEST_REL_PATH).exists())
            self.assertFalse((fake_home / BACKUPS_REL_DIR).exists())
            self.assertFalse((fake_home / MODELS_TARGET_REL_PATH).exists())

    def test_apply_backups_models_fenced_blocks_skills_and_safety_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = _build_valid_profile(root / "profile", manage_gemini_md=False)
            fake_home = root / "home"
            seeded = _seed_preexisting_home(fake_home)

            orig_claude_bytes = seeded["claude_md"].read_bytes()
            orig_claude_sha = _sha256_file(seeded["claude_md"])
            orig_settings_stat = os.lstat(seeded["settings_json"])
            orig_settings_bytes = seeded["settings_json"].read_bytes()
            orig_pinned_stat = os.lstat(seeded["pinned_plugin_file"])
            orig_pinned_bytes = seeded["pinned_plugin_file"].read_bytes()
            orig_unowned_bytes = seeded["unowned_agents_skill"].read_bytes()

            result = init_profile(profile_dir, home_dir=fake_home, apply=True)

            self.assertTrue(result["applied"])
            self.assertFalse(result["dry_run"])
            self.assertTrue((fake_home / MANIFEST_REL_PATH).is_file())
            self.assertIsNotNone(result["backup_dir"])
            self.assertTrue(Path(result["backup_dir"]).is_dir())

            # models.toml installed with target home tokens expanded
            models_target = fake_home / MODELS_TARGET_REL_PATH
            self.assertTrue(models_target.is_file())
            models_text = models_target.read_text(encoding="utf-8")
            self.assertIn(str(fake_home.resolve() / ".cache" / "ocx-models"), models_text)
            self.assertIn(str(fake_home.resolve() / ".config" / "ocx"), models_text)

            # CLAUDE.md preserves hand-written text verbatim and appends fenced block
            claude_text = seeded["claude_md"].read_text(encoding="utf-8")
            self.assertTrue(claude_text.startswith("# Hand-written Claude rules\n\nDo not delete my custom note.\n"))
            self.assertEqual(claude_text.count(FENCE_START), 1)
            self.assertEqual(claude_text.count(FENCE_END), 1)
            self.assertIn(f"Workspace root: {fake_home.resolve() / 'workspace'}", claude_text)

            # AGENTS.md created with only the fenced block
            agents_md = fake_home / ".agents" / "AGENTS.md"
            self.assertTrue(agents_md.is_file())
            agents_text = agents_md.read_text(encoding="utf-8")
            self.assertTrue(agents_text.startswith(FENCE_START + "\n"))
            self.assertTrue(agents_text.endswith(FENCE_END + "\n"))

            # GEMINI.md untouched because manage_gemini_md = false
            self.assertFalse((fake_home / ".gemini" / "GEMINI.md").exists())

            # Portable skill symlinked into both .agents/skills and .claude/skills
            for skill_root in (fake_home / ".agents" / "skills", fake_home / ".claude" / "skills"):
                link = skill_root / "portable-skill"
                self.assertTrue(link.is_symlink())
                self.assertEqual(Path(os.readlink(link)).resolve(), (profile_dir / "skills" / "portable-skill").resolve())

            # Pre-existing unowned skills skipped cleanly with reason exists_unowned
            skipped_by_path = {s["path"]: s for s in result["skipped_actions"]}
            self.assertEqual(
                skipped_by_path[str((fake_home / ".agents" / "skills" / "existing-skill").resolve())]["reason"],
                "exists_unowned",
            )
            self.assertEqual(
                skipped_by_path[str((fake_home / ".claude" / "skills" / "existing-skill").resolve())]["reason"],
                "exists_unowned",
            )
            self.assertEqual(seeded["unowned_agents_skill"].read_bytes(), orig_unowned_bytes)

            # Manifest records exact pre-apply backup & checksum for CLAUDE.md
            manifest = json.loads((fake_home / MANIFEST_REL_PATH).read_text(encoding="utf-8"))
            entries = {e["path"]: e for e in manifest["entries"]}
            claude_entry = entries[str(seeded["claude_md"].resolve())]
            self.assertTrue(claude_entry["existed_before"])
            self.assertEqual(claude_entry["sha256_before"], orig_claude_sha)
            self.assertEqual(Path(claude_entry["backup_path"]).read_bytes(), orig_claude_bytes)

            # Hard safety boundaries: plugins and settings.json completely untouched
            self.assertEqual(seeded["settings_json"].read_bytes(), orig_settings_bytes)
            self.assertEqual(os.lstat(seeded["settings_json"]).st_mtime_ns, orig_settings_stat.st_mtime_ns)
            self.assertEqual(seeded["pinned_plugin_file"].read_bytes(), orig_pinned_bytes)
            self.assertEqual(os.lstat(seeded["pinned_plugin_file"]).st_mtime_ns, orig_pinned_stat.st_mtime_ns)

    def test_managed_block_includes_planner_guardrails_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = _build_valid_profile(root / "profile")
            fake_home = root / "home"
            init_profile(profile_dir, home_dir=fake_home, apply=True)
            init_profile(profile_dir, home_dir=fake_home, apply=True)
            for rel in (Path(".agents") / "AGENTS.md", Path(".claude") / "CLAUDE.md"):
                text = (fake_home / rel).read_text(encoding="utf-8")
                self.assertEqual(text.count(PLANNER_GUARDRAILS), 1)
                inner = text[text.index(FENCE_START) : text.index(FENCE_END)]
                self.assertIn(PLANNER_GUARDRAILS, inner)
                for needle in ("Freeze packet scope", "Tier 1", "root-cause class",
                               "once on the merged wave", "pitloop accept --reason"):
                    self.assertIn(needle, inner)

    def test_planner_guardrails_are_tight_and_idempotent(self) -> None:
        self.assertEqual(len(PLANNER_GUARDRAILS.splitlines()), 6)  # heading + 5 bullets
        once = with_planner_guardrails("body\n")
        self.assertEqual(with_planner_guardrails(once), once)
        self.assertTrue(once.startswith("body\n\n"))
        self.assertEqual(with_planner_guardrails(""), PLANNER_GUARDRAILS + "\n")

    def test_idempotent_double_apply_produces_identical_bytes_and_no_duplicate_fences(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = _build_valid_profile(root / "profile")
            fake_home = root / "home"
            seeded = _seed_preexisting_home(fake_home)
            orig_claude_sha = _sha256_file(seeded["claude_md"])

            first = init_profile(profile_dir, home_dir=fake_home, apply=True)
            claude_after_first = seeded["claude_md"].read_bytes()
            agents_after_first = (fake_home / ".agents" / "AGENTS.md").read_bytes()
            models_after_first = (fake_home / MODELS_TARGET_REL_PATH).read_bytes()

            second = init_profile(profile_dir, home_dir=fake_home, apply=True)
            claude_after_second = seeded["claude_md"].read_bytes()
            agents_after_second = (fake_home / ".agents" / "AGENTS.md").read_bytes()
            models_after_second = (fake_home / MODELS_TARGET_REL_PATH).read_bytes()

            self.assertEqual(claude_after_first, claude_after_second)
            self.assertEqual(agents_after_first, agents_after_second)
            self.assertEqual(models_after_first, models_after_second)
            self.assertEqual(claude_after_second.decode("utf-8").count(FENCE_START), 1)
            self.assertEqual(claude_after_second.decode("utf-8").count(FENCE_END), 1)

            non_skipped = [a for a in second["planned_actions"] if a["action"] != "skip"]
            self.assertTrue(all(a["action"] == "unchanged" for a in non_skipped))

            # Original pre-apply backup & sha256_before remain preserved across re-apply
            manifest = json.loads((fake_home / MANIFEST_REL_PATH).read_text(encoding="utf-8"))
            entries = {e["path"]: e for e in manifest["entries"]}
            self.assertEqual(entries[str(seeded["claude_md"].resolve())]["sha256_before"], orig_claude_sha)
            self.assertEqual(first["backup_dir"], second["backup_dir"])

    def test_eject_restores_exact_pre_apply_sha256_and_removes_created_files_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = _build_valid_profile(root / "profile", manage_gemini_md=True)
            fake_home = root / "home"
            seeded = _seed_preexisting_home(fake_home)

            # Also pre-populate models.toml so we verify backup/restore on both rules and models.toml
            models_target = fake_home / MODELS_TARGET_REL_PATH
            models_target.parent.mkdir(parents=True, exist_ok=True)
            models_target.write_text("[custom]\nkeep = true\n", encoding="utf-8")

            pre_hashes = {
                "claude_md": _sha256_file(seeded["claude_md"]),
                "models_toml": _sha256_file(models_target),
                "settings_json": _sha256_file(seeded["settings_json"]),
                "pinned_plugin_file": _sha256_file(seeded["pinned_plugin_file"]),
                "unowned_agents_skill": _sha256_file(seeded["unowned_agents_skill"]),
            }

            # Apply twice to confirm eject still restores the original pre-apply baseline
            init_profile(profile_dir, home_dir=fake_home, apply=True)
            (profile_dir / "rules" / "global.md").write_text("Updated rule v2 at ${HOME}\n", encoding="utf-8")
            sync_profile(home_dir=fake_home, apply=True)

            report = eject_profile(fake_home)

            self.assertTrue(report["ejected"])
            self.assertTrue(report["manifest_removed"])
            self.assertFalse((fake_home / MANIFEST_REL_PATH).exists())

            # Every pre-existing modified file restored byte-for-byte
            self.assertEqual(_sha256_file(seeded["claude_md"]), pre_hashes["claude_md"])
            self.assertEqual(_sha256_file(models_target), pre_hashes["models_toml"])
            self.assertIn(str(seeded["claude_md"].resolve()), report["verified_hashes"])
            self.assertIn(str(models_target.resolve()), report["verified_hashes"])
            for info in report["verified_hashes"].values():
                self.assertTrue(info["verified"])
                self.assertEqual(info["expected_sha256"], info["actual_sha256"])

            # Every newly created file and skill symlink removed
            self.assertFalse((fake_home / ".agents" / "AGENTS.md").exists())
            self.assertFalse((fake_home / ".gemini" / "GEMINI.md").exists())
            self.assertFalse(os.path.lexists(fake_home / ".agents" / "skills" / "portable-skill"))
            self.assertFalse(os.path.lexists(fake_home / ".claude" / "skills" / "portable-skill"))

            # Pre-existing unowned & protected files remain completely intact
            self.assertEqual(_sha256_file(seeded["settings_json"]), pre_hashes["settings_json"])
            self.assertEqual(_sha256_file(seeded["pinned_plugin_file"]), pre_hashes["pinned_plugin_file"])
            self.assertEqual(_sha256_file(seeded["unowned_agents_skill"]), pre_hashes["unowned_agents_skill"])

    def test_eject_fails_closed_if_backup_checksum_is_corrupted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = _build_valid_profile(root / "profile")
            fake_home = root / "home"
            seeded = _seed_preexisting_home(fake_home)

            init_profile(profile_dir, home_dir=fake_home, apply=True)
            manifest = json.loads((fake_home / MANIFEST_REL_PATH).read_text(encoding="utf-8"))
            claude_entry = next(e for e in manifest["entries"] if e["path"] == str(seeded["claude_md"].resolve()))
            Path(claude_entry["backup_path"]).write_bytes(b"tampered backup bytes")

            with self.assertRaises(ProfileError) as ctx:
                eject_profile(fake_home)
            self.assertIn("checksum mismatch", str(ctx.exception))
            # Manifest and created files remain intact because pre-flight aborted before mutations
            self.assertTrue((fake_home / MANIFEST_REL_PATH).is_file())
            self.assertTrue((fake_home / ".agents" / "AGENTS.md").is_file())

    def test_validation_rejects_hardcoded_home_paths_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = _build_valid_profile(root / "profile-hardcoded")
            (profile_dir / "rules" / "global.md").write_text(
                "Never hardcode /Users/alice/projects in portable rules.\n",
                encoding="utf-8",
            )
            fake_home = root / "home"
            fake_home.mkdir()

            validation = validate_profile_dir(profile_dir, home_dir=fake_home)
            self.assertFalse(validation["valid"])
            self.assertTrue(any("/Users/alice" in err for err in validation["errors"]))

            with self.assertRaises(ProfileValidationError):
                init_profile(profile_dir, home_dir=fake_home, apply=True)
            self.assertEqual(_snapshot_tree(fake_home), {})

    def test_validation_rejects_linux_home_paths_and_invalid_toml_and_bad_context(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()

            # 1. Invalid TOML in models.toml
            p_bad_toml = _build_valid_profile(root / "bad-toml")
            (p_bad_toml / "models.toml").write_text("[broken\nnot valid toml ===\n", encoding="utf-8")
            val_toml = validate_profile_dir(p_bad_toml, home_dir=fake_home)
            self.assertFalse(val_toml["valid"])
            self.assertTrue(any("Invalid TOML in models.toml" in err for err in val_toml["errors"]))
            with self.assertRaises(ProfileValidationError):
                init_profile(p_bad_toml, home_dir=fake_home, apply=True)

            # 2. Hardcoded /home/bob in profile.toml
            p_linux = _build_valid_profile(root / "bad-linux")
            (p_linux / "profile.toml").write_text(
                (p_linux / "profile.toml").read_text(encoding="utf-8").replace("${HOME}/workspace", "/home/bob/work"),
                encoding="utf-8",
            )
            val_linux = validate_profile_dir(p_linux, home_dir=fake_home)
            self.assertFalse(val_linux["valid"])
            self.assertTrue(any("/home/bob" in err for err in val_linux["errors"]))

            # 3. Context with isolated = false
            p_ctx = _build_valid_profile(root / "bad-ctx")
            (p_ctx / "contexts" / "work.toml").write_text(
                'tree_root = "${HOME}/work"\nscope = "work"\nisolated = false\n',
                encoding="utf-8",
            )
            val_ctx = validate_profile_dir(p_ctx, home_dir=fake_home)
            self.assertFalse(val_ctx["valid"])
            self.assertTrue(any("isolated = true" in err for err in val_ctx["errors"]))

            # 4. Missing required adoption boolean
            p_adopt = _build_valid_profile(root / "bad-adopt")
            (p_adopt / "profile.toml").write_text(
                "[workspace]\n[runtime]\n[hygiene]\n[adoption]\nmanage_claude_md = true\n",
                encoding="utf-8",
            )
            val_adopt = validate_profile_dir(p_adopt, home_dir=fake_home)
            self.assertFalse(val_adopt["valid"])
            self.assertTrue(any("manage_agents_md" in err for err in val_adopt["errors"]))

    def test_fenced_block_preserves_prefix_and_suffix_and_rejects_malformed_fences(self) -> None:
        original = (
            "# Prefix\nKeep top.\n\n"
            f"{FENCE_START}\nold body\n{FENCE_END}\n\n"
            "# Suffix\nKeep bottom.\n"
        )
        updated = apply_fenced_block(original, "new body\nline two")
        self.assertEqual(
            updated,
            "# Prefix\nKeep top.\n\n"
            f"{FENCE_START}\nnew body\nline two\n{FENCE_END}\n\n"
            "# Suffix\nKeep bottom.\n",
        )
        with self.assertRaises(ProfileError):
            apply_fenced_block(f"broken {FENCE_START} without end", "body")

    def test_safety_boundary_rejects_plugins_and_settings_including_via_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = (Path(tmp) / "home").resolve()
            (fake_home / ".claude" / "plugins" / "pinned-kit").mkdir(parents=True)
            with self.assertRaises(ProfileSafetyError):
                _assert_safe_target_path(fake_home / ".claude" / "settings.json", fake_home)
            with self.assertRaises(ProfileSafetyError):
                _assert_safe_target_path(
                    fake_home / ".claude" / "plugins" / "pinned-kit" / "config.json",
                    fake_home,
                )
            # Even a symlink pointing into plugins/ must be rejected
            escape_link = fake_home / ".claude" / "CLAUDE.md"
            os.symlink(fake_home / ".claude" / "plugins" / "pinned-kit" / "notes.md", escape_link)
            with self.assertRaises(ProfileSafetyError):
                _assert_safe_target_path(escape_link, fake_home)

    def test_profile_status_detects_clean_drift_and_missing_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = _build_valid_profile(root / "profile")
            fake_home = root / "home"
            seeded = _seed_preexisting_home(fake_home)

            before = profile_status(home_dir=fake_home)
            self.assertFalse(before["installed"])

            init_profile(profile_dir, home_dir=fake_home, apply=True)
            clean = profile_status(home_dir=fake_home)
            self.assertTrue(clean["installed"])
            self.assertEqual(clean["profile_source"], str(profile_dir.resolve()))
            self.assertFalse(clean["drift_detected"])
            self.assertTrue(clean["backups_present"])
            self.assertEqual(clean["backup_count"], 1)

            # Introduce drift in CLAUDE.md
            seeded["claude_md"].write_text(
                seeded["claude_md"].read_text(encoding="utf-8") + "\n# Extra edit\n",
                encoding="utf-8",
            )
            drifted = profile_status(home_dir=fake_home)
            self.assertTrue(drifted["drift_detected"])
            self.assertIn(str(seeded["claude_md"].resolve()), drifted["drifted_paths"])

            # Delete backup and verify status flags missing backup
            manifest = json.loads((fake_home / MANIFEST_REL_PATH).read_text(encoding="utf-8"))
            claude_entry = next(e for e in manifest["entries"] if e["path"] == str(seeded["claude_md"].resolve()))
            Path(claude_entry["backup_path"]).unlink()
            missing_bk = profile_status(home_dir=fake_home)
            self.assertFalse(missing_bk["backups_present"])
            self.assertEqual(len(missing_bk["missing_backups"]), 1)

    def test_cli_end_to_end_init_status_sync_eject_and_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            profile_dir = _build_valid_profile(root / "profile")
            fake_home = root / "home"
            seeded = _seed_preexisting_home(fake_home)
            orig_claude_sha = _sha256_file(seeded["claude_md"])
            before_snap = _snapshot_tree(fake_home)

            # 1. CLI init dry-run (default)
            code, out, err = _run_cli(
                ["profile", "init", "--from", str(profile_dir), "--home", str(fake_home), "--json"]
            )
            self.assertEqual(code, 0, msg=err)
            payload = json.loads(out)
            self.assertFalse(payload["applied"])
            self.assertTrue(payload["dry_run"])
            self.assertEqual(_snapshot_tree(fake_home), before_snap)

            # 2. CLI init --apply
            code, out, err = _run_cli(
                ["profile", "init", "--from", str(profile_dir), "--home", str(fake_home), "--apply", "--json"]
            )
            self.assertEqual(code, 0, msg=err)
            applied = json.loads(out)
            self.assertTrue(applied["applied"])

            # 3. CLI status (JSON + human text)
            code, out, err = _run_cli(["profile", "status", "--home", str(fake_home), "--json"])
            self.assertEqual(code, 0, msg=err)
            st = json.loads(out)
            self.assertTrue(st["installed"])
            self.assertFalse(st["drift_detected"])
            self.assertTrue(st["backups_present"])

            code, out, err = _run_cli(["profile", "status", "--home", str(fake_home)])
            self.assertEqual(code, 0, msg=err)
            self.assertIn("Profile status [CLEAN]", out)

            # 4. Update profile, CLI sync dry-run leaves files unchanged, sync --apply updates
            (profile_dir / "rules" / "global.md").write_text("Updated via sync for ${HOME}\n", encoding="utf-8")
            claude_before_sync = seeded["claude_md"].read_bytes()

            code, out, err = _run_cli(["profile", "sync", "--home", str(fake_home), "--json"])
            self.assertEqual(code, 0, msg=err)
            sync_dry = json.loads(out)
            self.assertFalse(sync_dry["applied"])
            self.assertEqual(seeded["claude_md"].read_bytes(), claude_before_sync)

            code, out, err = _run_cli(["profile", "sync", "--home", str(fake_home), "--apply", "--json"])
            self.assertEqual(code, 0, msg=err)
            sync_applied = json.loads(out)
            self.assertTrue(sync_applied["applied"])
            self.assertIn("Updated via sync", seeded["claude_md"].read_text(encoding="utf-8"))

            # 5. CLI eject restores original CLAUDE.md SHA-256 and removes created files
            code, out, err = _run_cli(["profile", "eject", "--home", str(fake_home), "--json"])
            self.assertEqual(code, 0, msg=err)
            ejected = json.loads(out)
            self.assertTrue(ejected["ejected"])
            self.assertEqual(_sha256_file(seeded["claude_md"]), orig_claude_sha)
            self.assertFalse((fake_home / MODELS_TARGET_REL_PATH).exists())

            # 6. CLI init fails closed (exit 1) on hardcoded path profile
            bad_dir = _build_valid_profile(root / "bad-profile")
            (bad_dir / "rules" / "global.md").write_text("Bad /Users/alice/secret\n", encoding="utf-8")
            code, out, err = _run_cli(
                ["profile", "init", "--from", str(bad_dir), "--home", str(fake_home), "--apply"]
            )
            self.assertEqual(code, 1)
            self.assertIn("/Users/alice", err)
            self.assertFalse((fake_home / MANIFEST_REL_PATH).exists())

    def test_symlinked_skill_source_rejected_and_preexisting_matching_symlink_preserved_on_eject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_home.mkdir()

            # 1. Symlinked skill directory inside profile/skills/ is rejected fail-closed
            outside = root / "outside-secret"
            outside.mkdir()
            (outside / "SKILL.md").write_text("---\nname: evil\n---\n", encoding="utf-8")
            bad_profile = _build_valid_profile(root / "sym-profile")
            os.symlink(outside, bad_profile / "skills" / "evil")
            val = validate_profile_dir(bad_profile, home_dir=fake_home)
            self.assertFalse(val["valid"])
            self.assertTrue(any("symlink" in err.lower() for err in val["errors"]))
            with self.assertRaises(ProfileValidationError):
                init_profile(bad_profile, home_dir=fake_home, apply=True)

            # 2. Pre-existing user symlink pointing to the same skill target is NOT deleted on eject
            good_profile = _build_valid_profile(root / "good-profile")
            src_skill = (good_profile / "skills" / "portable-skill").resolve()
            pre_link = fake_home / ".agents" / "skills" / "portable-skill"
            pre_link.parent.mkdir(parents=True, exist_ok=True)
            os.symlink(str(src_skill), pre_link)

            applied = init_profile(good_profile, home_dir=fake_home, apply=True)
            resolved_pre = str(pre_link.parent.resolve() / pre_link.name)
            skipped_pre = [
                a for a in applied["planned_actions"]
                if a["path"] == resolved_pre and a["action"] == "skip" and a["reason"] == "exists_unowned"
            ]
            self.assertEqual(len(skipped_pre), 1)
            eject_profile(fake_home)
            self.assertTrue(pre_link.is_symlink(), "Pre-existing unowned symlink must survive eject")
            self.assertEqual(os.readlink(pre_link), str(src_skill))


if __name__ == "__main__":
    unittest.main()
