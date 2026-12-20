"""Hermetic tests for local SKILL.md parsing, tree-isolated discovery, and matching."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from ocx.skill_match import (
    SkillEntry,
    SkillMatch,
    discover_skills,
    format_skill_pointers,
    match_skills,
    parse_skill_frontmatter,
)


def _write_skill(skills_root: Path, folder: str, content: str) -> Path:
    skill_dir = skills_root / folder
    skill_dir.mkdir(parents=True, exist_ok=True)
    skill_md = skill_dir / "SKILL.md"
    skill_md.write_text(content, encoding="utf-8")
    return skill_md


class FrontmatterParsingTests(unittest.TestCase):
    def test_single_line_and_quoted_frontmatter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p1 = _write_skill(
                root,
                "plain-skill",
                "---\n"
                "name: plain-skill\n"
                'description: Audit release pipelines. Triggers include "check release", /plain-skill. '
                "Not for local unit tests.\n"
                "---\n"
                "# Body\n",
            )
            e1 = parse_skill_frontmatter(p1, scope="repo")
            assert e1 is not None
            self.assertEqual(e1.name, "plain-skill")
            self.assertEqual(e1.scope, "repo")
            self.assertEqual(e1.path, p1)
            self.assertIn("check release", e1.triggers)
            self.assertIn("/plain-skill", e1.triggers)
            self.assertEqual(e1.excludes, ("Not for local unit tests",))

            p2 = _write_skill(
                root,
                "quoted-skill",
                "---\n"
                'name: "quoted-skill" # inline comment\n'
                'description: "Use when \\"format sql\\" or \\"lint queries\\" is needed. '
                'Excludes schema migrations and seed scripts."\n'
                "---\n",
            )
            e2 = parse_skill_frontmatter(p2)
            assert e2 is not None
            self.assertEqual(e2.name, "quoted-skill")
            self.assertEqual(e2.triggers, ("format sql", "lint queries"))
            self.assertEqual(e2.excludes, ("Excludes schema migrations and seed scripts",))

            p3 = _write_skill(
                root,
                "single-quoted",
                "---\n"
                "name: 'single-quoted'\n"
                "description: 'Use when asked for ''plain english'' or \"simple wording\".'\n"
                "---\n",
            )
            e3 = parse_skill_frontmatter(p3)
            assert e3 is not None
            self.assertEqual(e3.name, "single-quoted")
            self.assertIn("plain english", e3.triggers)
            self.assertIn("simple wording", e3.triggers)

    def test_block_scalars_literal_and_folded(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            p_folded = _write_skill(
                root,
                "folded-skill",
                "---\n"
                "name: folded-skill\n"
                "description: >-\n"
                "  Generate standalone architecture diagrams with inline SVG.\n"
                '  Triggers include "draw diagram", "system flowchart".\n'
                "  Excludes photo editing and audio files.\n"
                "metadata:\n"
                "  owner: platform\n"
                "  nested:\n"
                "    version: 2\n"
                "---\n"
                "Body content ignored.\n",
            )
            ef = parse_skill_frontmatter(p_folded)
            assert ef is not None
            self.assertEqual(ef.name, "folded-skill")
            self.assertIn("standalone architecture diagrams with inline SVG.", ef.description)
            self.assertNotIn("\n", ef.description)
            self.assertEqual(ef.triggers, ("draw diagram", "system flowchart"))
            self.assertEqual(ef.excludes, ("Excludes photo editing and audio files",))

            p_literal = _write_skill(
                root,
                "literal-skill",
                "---\n"
                "name: literal-skill\n"
                "description: |\n"
                "  Run deep incident postmortems.\n"
                '  Use when "postmortem draft" or /postmortem is requested.\n'
                "  Not for routine typo fixes.\n"
                "---\n",
            )
            el = parse_skill_frontmatter(p_literal)
            assert el is not None
            self.assertEqual(el.name, "literal-skill")
            self.assertIn("\n", el.description)
            self.assertIn("/postmortem", el.triggers)
            self.assertIn("postmortem draft", el.triggers)
            self.assertEqual(el.excludes, ("Not for routine typo fixes",))

    def test_malformed_and_missing_files_return_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertIsNone(parse_skill_frontmatter(root / "does-not-exist" / "SKILL.md"))

            cases = {
                "no-opening": "name: bad\ndescription: missing fences\n",
                "unclosed": "---\nname: unclosed\ndescription: never closed\n",
                "missing-name": "---\ndescription: only description here\n---\n",
                "broken-quote": '---\nname: "unterminated\ndescription: broken\n---\n',
                "garbage-lines": "---\nnot valid yaml at all\n---\n",
                "oversized-fm": "---\nname: huge\ndescription: " + ("x" * 5000) + "\n---\n",
            }
            for folder, content in cases.items():
                path = _write_skill(root, folder, content)
                self.assertIsNone(parse_skill_frontmatter(path), f"Expected None for {folder}")

    def test_large_markdown_body_after_small_frontmatter_parses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _write_skill(
                root,
                "big-body",
                "---\nname: big-body\ndescription: Compact header with huge docs.\n---\n"
                + ("# Section\nDetails line.\n" * 10000),
            )
            entry = parse_skill_frontmatter(path)
            assert entry is not None
            self.assertEqual(entry.name, "big-body")

    def test_file_paths_not_extracted_as_slash_triggers(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = _write_skill(
                root,
                "path-safe",
                "---\n"
                "name: path-safe\n"
                "description: Inspect src/core/router.py and config/app.yaml for errors.\n"
                "---\n",
            )
            entry = parse_skill_frontmatter(path)
            assert entry is not None
            self.assertEqual(entry.triggers, ())


class MatchingAndScoringTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.repo = self.root / "repo"
        (self.repo / ".git").mkdir(parents=True)
        self.global_dir = self.root / "global-skills"
        self.global_dir.mkdir(parents=True)

        _write_skill(
            self.global_dir,
            "moonshot",
            "---\n"
            "name: moonshot\n"
            'description: Design ambitious multi-stage architecture proposals. '
            'Triggers include "/moonshot", "ambitious blueprint". '
            "Not for minor typo fixes.\n"
            "---\n",
        )
        _write_skill(
            self.global_dir,
            "retro-audit",
            "---\n"
            "name: retro-audit\n"
            "description: >-\n"
            "  Mine session logs, repeated corrections, and workflow friction.\n"
            '  Triggers include "run a retro", "what wastes time".\n'
            "  Excludes reviewing diffs, isolated token counts, and already-decided changes.\n"
            "---\n",
        )
        _write_skill(
            self.global_dir,
            "diagram-craft",
            "---\n"
            "name: diagram-craft\n"
            "description: Create architecture, sequence, and data flow diagrams as standalone HTML with inline SVG.\n"
            "---\n",
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_explicit_slash_command_matches_strongly(self) -> None:
        matches = match_skills(
            "Run /moonshot for the next-generation scheduler",
            cwd=self.repo,
            global_skills_dir=self.global_dir,
        )
        self.assertGreaterEqual(len(matches), 1)
        self.assertEqual(matches[0].name, "moonshot")
        self.assertGreaterEqual(matches[0].score, 1.0)
        self.assertIn("/moonshot", matches[0].reason)
        payload = matches[0].to_dict()
        self.assertEqual(payload["name"], "moonshot")
        self.assertEqual(payload["scope"], "global")
        self.assertTrue(payload["path"].endswith("moonshot/SKILL.md"))

    def test_file_path_does_not_trigger_exact_skill_name_boost(self) -> None:
        matches = match_skills(
            "Rename variable inside src/moonshot/helper.py",
            cwd=self.repo,
            global_skills_dir=self.global_dir,
        )
        names = [m.name for m in matches]
        self.assertNotIn("moonshot", names)

    def test_quoted_trigger_phrase_matches(self) -> None:
        matches = match_skills(
            "Please run a retro on last week",
            cwd=self.repo,
            global_skills_dir=self.global_dir,
        )
        self.assertEqual([m.name for m in matches], ["retro-audit"])
        self.assertGreaterEqual(matches[0].score, 0.75)
        self.assertIn("run a retro", matches[0].reason)

    def test_token_overlap_matches_without_explicit_trigger(self) -> None:
        matches = match_skills(
            "Build a standalone HTML data flow architecture diagram with SVG",
            cwd=self.repo,
            global_skills_dir=self.global_dir,
        )
        self.assertGreaterEqual(len(matches), 1)
        self.assertEqual(matches[0].name, "diagram-craft")
        self.assertGreaterEqual(matches[0].score, 0.20)
        self.assertLessEqual(matches[0].score, 0.60)

    def test_exclusion_phrase_suppresses_false_match(self) -> None:
        # Shares topical tokens ("session", "workflow") with retro-audit,
        # but hits its explicit exclusion ("reviewing diffs").
        matches = match_skills(
            "Help with reviewing diffs from my workflow session",
            cwd=self.repo,
            global_skills_dir=self.global_dir,
        )
        self.assertNotIn("retro-audit", [m.name for m in matches])

    def test_unrelated_task_returns_empty_list(self) -> None:
        self.assertEqual(
            match_skills(
                "Calculate quarterly payroll taxes in spreadsheets",
                cwd=self.repo,
                global_skills_dir=self.global_dir,
            ),
            [],
        )
        self.assertEqual(
            match_skills("   ", cwd=self.repo, global_skills_dir=self.global_dir),
            [],
        )
        self.assertEqual(
            match_skills(
                "/moonshot", cwd=self.repo, global_skills_dir=self.global_dir, top_k=0
            ),
            [],
        )

    def test_format_skill_pointers(self) -> None:
        self.assertEqual(format_skill_pointers([]), "")
        sample = [
            SkillMatch(
                name="moonshot",
                path="/skills/moonshot/SKILL.md",
                scope="repo",
                score=1.25,
                reason="explicit /moonshot",
            ),
            SkillMatch(
                name="diagram-craft",
                path="/skills/diagram-craft/SKILL.md",
                scope="global",
                score=0.42,
                reason="token overlap (diagram, svg)",
            ),
        ]
        rendered = format_skill_pointers(sample)
        self.assertEqual(
            rendered,
            "Read /skills/moonshot/SKILL.md before proceeding (moonshot: explicit /moonshot)\n"
            "Read /skills/diagram-craft/SKILL.md before proceeding "
            "(diagram-craft: token overlap (diagram, svg))",
        )


class TreeIsolationTests(unittest.TestCase):
    def test_sibling_tree_never_discovered_and_repo_overrides_tree_and_global(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp).resolve()
            global_dir = fake_home / ".agents" / "skills"

            tree_a = fake_home / "workspace-alpha"
            repo_a = tree_a / "projects" / "repo-one"
            (repo_a / ".git").mkdir(parents=True)
            cwd_a = repo_a / "src" / "pkg"
            cwd_a.mkdir(parents=True)

            tree_b = fake_home / "workspace-beta"
            (tree_b / "projects" / "repo-two").mkdir(parents=True)

            # Global skills
            global_shared = _write_skill(
                global_dir,
                "shared-skill",
                "---\nname: shared-skill\ndescription: Global shared skill.\n---\n",
            )
            _write_skill(
                global_dir,
                "global-only",
                "---\nname: global-only\ndescription: Only available globally.\n---\n",
            )
            # Tree A skills (includes override of shared-skill)
            tree_a_shared = _write_skill(
                tree_a / ".agents" / "skills",
                "shared-skill",
                "---\nname: shared-skill\ndescription: Tree alpha shared skill.\n---\n",
            )
            tree_a_only = _write_skill(
                tree_a / ".agents" / "skills",
                "alpha-tree-skill",
                "---\nname: alpha-tree-skill\ndescription: Active tree alpha skill.\n---\n",
            )
            # Repo A skill (overrides both tree and global for shared-skill)
            repo_a_shared = _write_skill(
                repo_a / ".agents" / "skills",
                "shared-skill",
                "---\nname: shared-skill\ndescription: Repo one override skill.\n---\n",
            )
            # Sibling Tree B skill (MUST NEVER be discovered from Tree A)
            _write_skill(
                tree_b / ".agents" / "skills",
                "beta-secret-skill",
                "---\nname: beta-secret-skill\ndescription: Sibling tree beta skill. Triggers include \"/beta-secret-skill\".\n---\n",
            )
            # Malformed skill in repo A (must be skipped cleanly)
            _write_skill(
                repo_a / ".agents" / "skills",
                "broken-skill",
                "not frontmatter at all\n",
            )

            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                entries = discover_skills(cwd=cwd_a, global_skills_dir=global_dir)

            by_name = {e.name: e for e in entries}
            self.assertNotIn("beta-secret-skill", by_name)
            self.assertIn("shared-skill", by_name)
            self.assertIn("alpha-tree-skill", by_name)
            self.assertIn("global-only", by_name)

            # Repo overrides both tree and global
            self.assertEqual(by_name["shared-skill"].scope, "repo")
            self.assertEqual(by_name["shared-skill"].path, repo_a_shared)
            self.assertEqual(by_name["alpha-tree-skill"].scope, "tree")
            self.assertEqual(by_name["alpha-tree-skill"].path, tree_a_only)
            self.assertEqual(by_name["global-only"].scope, "global")

            # Remove repo override -> tree overrides global
            repo_a_shared.unlink()
            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                entries_after = discover_skills(cwd=cwd_a, global_skills_dir=global_dir)
            by_name_after = {e.name: e for e in entries_after}
            self.assertEqual(by_name_after["shared-skill"].scope, "tree")
            self.assertEqual(by_name_after["shared-skill"].path, tree_a_shared)

            # Remove tree override -> falls back to global
            tree_a_shared.unlink()
            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                entries_global = discover_skills(cwd=cwd_a, global_skills_dir=global_dir)
            by_name_global = {e.name: e for e in entries_global}
            self.assertEqual(by_name_global["shared-skill"].scope, "global")
            self.assertEqual(by_name_global["shared-skill"].path, global_shared)

    def test_home_global_not_leaked_when_global_dir_overridden(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp).resolve()
            _write_skill(
                fake_home / ".agents" / "skills",
                "home-global",
                "---\nname: home-global\ndescription: Real home global skill.\n---\n",
            )
            project = fake_home / "workspace-alpha" / "app"
            project.mkdir(parents=True)
            empty_global = fake_home / "isolated-global"
            empty_global.mkdir(parents=True)

            with patch.dict(os.environ, {"HOME": str(fake_home)}):
                entries = discover_skills(cwd=project, global_skills_dir=empty_global)
            self.assertEqual(entries, [])

    def test_git_root_stops_upward_walk_outside_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            # Skill placed above a standalone git repo outside HOME
            _write_skill(
                base / ".agents" / "skills",
                "above-git-root",
                "---\nname: above-git-root\ndescription: Should not cross git root.\n---\n",
            )
            repo = base / "standalone-repo"
            (repo / ".git").mkdir(parents=True)
            sub = repo / "pkg"
            sub.mkdir(parents=True)
            _write_skill(
                repo / ".agents" / "skills",
                "inside-repo",
                "---\nname: inside-repo\ndescription: Repo skill inside git root.\n---\n",
            )
            empty_global = base / "empty-global"
            empty_global.mkdir(parents=True)

            entries = discover_skills(cwd=sub, global_skills_dir=empty_global)
            self.assertEqual([e.name for e in entries], ["inside-repo"])
            self.assertEqual(entries[0].scope, "repo")

    def test_extra_dirs_discovered_and_scoped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            (repo / ".git").mkdir(parents=True)
            extra = base / "extra-skills"
            empty_global = base / "empty-global"
            empty_global.mkdir(parents=True)

            _write_skill(
                extra,
                "custom-helper",
                '---\nname: custom-helper\ndescription: Helper skill. Triggers include "run helper".\n---\n',
            )
            matches = match_skills(
                "Please run helper now",
                cwd=repo,
                global_skills_dir=empty_global,
                extra_dirs=(extra,),
            )
            self.assertEqual(len(matches), 1)
            self.assertEqual(matches[0].name, "custom-helper")
            self.assertEqual(matches[0].scope, "global")

    def test_tie_breaking_prefers_repo_over_global(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            (repo / ".git").mkdir(parents=True)
            global_dir = base / "global"

            _write_skill(
                global_dir,
                "alpha-global",
                '---\nname: alpha-global\ndescription: Tool. Triggers include "same trigger".\n---\n',
            )
            _write_skill(
                repo / ".agents" / "skills",
                "zeta-repo",
                '---\nname: zeta-repo\ndescription: Tool. Triggers include "same trigger".\n---\n',
            )
            matches = match_skills(
                "Invoke same trigger immediately",
                cwd=repo,
                global_skills_dir=global_dir,
                top_k=2,
            )
            self.assertEqual([m.name for m in matches], ["zeta-repo", "alpha-global"])


class GlobalSkillsOptInTests(unittest.TestCase):
    """The global skills directory is opt-in through an argument or workflow.toml."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.config_dir = self.base / "config"
        self.config_dir.mkdir()
        (self.config_dir / "config.json").write_text("{}", encoding="utf-8")
        self.repo = self.base / "repo"
        (self.repo / ".git").mkdir(parents=True)
        _write_skill(
            self.repo / ".agents" / "skills", "repo-skill",
            '---\nname: repo-skill\ndescription: Repo tool. Triggers include "repo action".\n---\n',
        )
        env = patch.dict(os.environ, {
            "HOME": str(self.home),
            "PITLOOP_CONFIG_PATH": str(self.config_dir / "config.json"),
        })
        env.start()
        self.addCleanup(env.stop)
        # A runner may set its own config or profile; clear them so only this config applies.
        for key in ("OCX_CONFIG_PATH", "PITLOOP_PROFILE", "OCX_PROFILE", "XDG_CONFIG_HOME"):
            os.environ.pop(key, None)

    def _home_skill(self) -> None:
        _write_skill(
            self.home / ".agents" / "skills", "home-skill",
            '---\nname: home-skill\ndescription: Home tool. Triggers include "home action".\n---\n',
        )

    def test_empty_home_scans_repo_and_extra_dirs_without_error(self) -> None:
        extra = self.base / "extra"
        _write_skill(extra, "extra-skill", "---\nname: extra-skill\ndescription: Extra tool.\n---\n")
        entries = discover_skills(cwd=self.repo, extra_dirs=(extra,))
        self.assertEqual(sorted((e.name, e.scope) for e in entries),
                         [("extra-skill", "global"), ("repo-skill", "repo")])

    def test_home_skills_dir_is_not_scanned_without_configuration(self) -> None:
        self._home_skill()
        entries = discover_skills(cwd=self.repo)
        self.assertEqual([e.name for e in entries], ["repo-skill"])

    def test_workflow_global_dir_is_scanned_when_configured(self) -> None:
        self._home_skill()
        (self.config_dir / "workflow.toml").write_text(
            '[skills]\nglobal_dir = "~/.agents/skills"\n', encoding="utf-8")
        entries = discover_skills(cwd=self.repo)
        self.assertEqual(sorted((e.name, e.scope) for e in entries),
                         [("home-skill", "global"), ("repo-skill", "repo")])

    def test_workflow_global_dir_expands_environment_variables(self) -> None:
        self._home_skill()
        (self.config_dir / "workflow.toml").write_text(
            '[skills]\nglobal_dir = "${HOME}/.agents/skills"\n', encoding="utf-8")
        entries = discover_skills(cwd=self.repo)
        self.assertEqual(sorted((e.name, e.scope) for e in entries),
                         [("home-skill", "global"), ("repo-skill", "repo")])

    def test_explicit_argument_wins_over_workflow_setting(self) -> None:
        self._home_skill()
        (self.config_dir / "workflow.toml").write_text(
            '[skills]\nglobal_dir = "~/.agents/skills"\n', encoding="utf-8")
        other = self.base / "other-global"
        _write_skill(other, "other-skill", "---\nname: other-skill\ndescription: Other tool.\n---\n")
        entries = discover_skills(cwd=self.repo, global_skills_dir=other)
        self.assertEqual(sorted(e.name for e in entries), ["other-skill", "repo-skill"])

    def test_cli_skill_match_uses_workflow_global_dir(self) -> None:
        import contextlib
        import io
        import json

        from ocx import cli

        def run() -> list[str]:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(["skill-match", "--task", "please do the home action",
                                 "--cwd", str(self.repo), "--json"])
            self.assertEqual(code, 0)
            return [m["name"] for m in json.loads(out.getvalue())["matches"]]

        self._home_skill()
        self.assertEqual(run(), [])
        (self.config_dir / "workflow.toml").write_text(
            '[skills]\nglobal_dir = "~/.agents/skills"\n', encoding="utf-8")
        self.assertEqual(run(), ["home-skill"])
        (self.config_dir / "workflow.toml").write_text(
            '[skills]\nglobal_dir = "${HOME}/.agents/skills"\n', encoding="utf-8")
        self.assertEqual(run(), ["home-skill"])


class PerformanceTests(unittest.TestCase):
    def test_25_synthetic_skills_under_50ms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            repo = base / "repo"
            (repo / ".git").mkdir(parents=True)
            skills_dir = base / "global-skills"

            for idx in range(25):
                _write_skill(
                    skills_dir,
                    f"synthetic-skill-{idx:02d}",
                    "---\n"
                    f"name: synthetic-skill-{idx:02d}\n"
                    "description: >-\n"
                    f"  Automated workflow handler number {idx} for domain topic_{idx}.\n"
                    f'  Triggers include "trigger phrase {idx}", "/synthetic-skill-{idx:02d}".\n'
                    f"  Excludes unrelated domain_{idx + 100} and legacy batch jobs.\n"
                    "---\n"
                    + ("Detailed documentation body.\n" * 100),
                )

            t0 = time.perf_counter()
            matches = match_skills(
                "Please run trigger phrase 17 on topic_17",
                cwd=repo,
                global_skills_dir=skills_dir,
                top_k=2,
            )
            elapsed_ms = (time.perf_counter() - t0) * 1000.0

            self.assertLess(elapsed_ms, 50.0, f"Expected <50ms, got {elapsed_ms:.2f}ms")
            self.assertGreaterEqual(len(matches), 1)
            self.assertEqual(matches[0].name, "synthetic-skill-17")


if __name__ == "__main__":
    unittest.main()
