"""Hermetic tests for scripts/commit_msg_hygiene.py. Only synthetic fixture words are used.

Every test isolates config through a temporary HOME and PITLOOP_HYGIENE_CONFIG, so the real
user blocklist is never read.
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "commit_msg_hygiene.py"

WORD = "acme-corp"
OTHER_WORD = "internal-tag-99"
REGEX = r"\bruling-[0-9a-f]{8}\b"
REGEX_HIT = "ruling-deadbeef"
SCISSORS = "# ------------------------ >8 ------------------------"


def load_module():
    spec = importlib.util.spec_from_file_location("commit_msg_hygiene_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


hygiene = load_module()


def clean_env(home: Path, config: Path | None = None, **extra: str) -> dict[str, str]:
    """A minimal environment, like `env -i`: no PYTHONPATH, temp HOME, git config files off."""
    path_dirs: list[str] = [str(Path(sys.executable).parent)]
    found = shutil.which("git")
    if found and str(Path(found).parent) not in path_dirs:
        path_dirs.append(str(Path(found).parent))
    path_dirs += ["/usr/bin", "/bin"]
    env = {
        "PATH": os.pathsep.join(path_dirs),
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_SYSTEM": "/dev/null",
        "GIT_AUTHOR_NAME": "Fixture Author",
        "GIT_AUTHOR_EMAIL": "author@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture Author",
        "GIT_COMMITTER_EMAIL": "author@example.invalid",
    }
    if config is not None:
        env["PITLOOP_HYGIENE_CONFIG"] = str(config)
    env.update(extra)
    return env


class HygieneTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.tmp = Path(temporary.name).resolve()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.config_path = self.tmp / "blocklist.json"
        patcher = mock.patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("PITLOOP_HYGIENE_CONFIG", None)
        self.env = {"HOME": str(self.home), "PITLOOP_HYGIENE_CONFIG": str(self.config_path)}

    def write_config(self, data, path: Path | None = None) -> Path:
        target = path or self.config_path
        target.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        return target

    def load(self):
        return hygiene.load_hygiene_config(env=self.env)

    def run_cli(self, *args: str, config: Path | None = None, cwd: Path | None = None):
        env = clean_env(self.home, self.config_path if config is None else config)
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env, cwd=cwd or self.tmp,
                              capture_output=True, text=True)


class StandaloneTests(HygieneTestCase):
    def test_script_is_executable_and_has_no_package_dependency(self) -> None:
        self.assertTrue(SCRIPT.stat().st_mode & stat.S_IXUSR)
        self.assertEqual(SCRIPT.read_text(encoding="utf-8").splitlines()[0], "#!/usr/bin/env python3")
        self.assertNotIn("ocx", [line.split()[1].split(".")[0] for line in
                                 SCRIPT.read_text(encoding="utf-8").splitlines()
                                 if line.startswith(("import ", "from ")) and len(line.split()) > 1])

    def test_cli_runs_without_src_on_pythonpath(self) -> None:
        self.write_config({"blocked_words": [WORD]})
        message = self.tmp / "msg.txt"
        message.write_text(f"fine message\nmentions {WORD} here\n", encoding="utf-8")
        env = clean_env(self.home, self.config_path)
        self.assertNotIn("PYTHONPATH", env)
        blocked = subprocess.run([str(SCRIPT), str(message)], env=env, cwd=self.tmp,
                                 capture_output=True, text=True)
        self.assertEqual(blocked.returncode, 1, blocked.stderr)
        message.write_text("plain message\n", encoding="utf-8")
        passed = subprocess.run([str(SCRIPT), str(message)], env=env, cwd=self.tmp,
                                capture_output=True, text=True)
        self.assertEqual(passed.returncode, 0, passed.stderr)

    def test_config_resolution_order(self) -> None:
        explicit = self.tmp / "explicit.json"
        self.assertEqual(hygiene.resolve_config_path(explicit, self.env), explicit)
        self.assertEqual(hygiene.resolve_config_path(None, self.env), self.config_path)
        blank = {"HOME": str(self.home), "PITLOOP_HYGIENE_CONFIG": "   "}
        self.assertEqual(hygiene.resolve_config_path(None, blank),
                         self.home / ".config" / "pitloop" / "hygiene-blocklist.json")
        self.assertEqual(hygiene.resolve_config_path(None, {"HOME": str(self.home)}),
                         self.home / ".config" / "pitloop" / "hygiene-blocklist.json")

    def test_empty_explicit_config_fails_closed(self) -> None:
        self.write_config({"blocked_words": [WORD]})
        for blank in ("", "   "):
            with self.subTest(blank=repr(blank)):
                with self.assertRaises(ValueError):
                    hygiene.load_hygiene_config(blank, self.env)
                message = self.tmp / "msg.txt"
                message.write_text("plain message\n", encoding="utf-8")
                result = self.run_cli("--config", blank, str(message))
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("config error", result.stderr)

    def test_default_home_path_is_used_when_no_override(self) -> None:
        default = self.home / ".config" / "pitloop" / "hygiene-blocklist.json"
        default.parent.mkdir(parents=True)
        self.write_config({"blocked_words": [WORD]}, default)
        config = hygiene.load_hygiene_config(env={"HOME": str(self.home)})
        self.assertEqual(config.blocked_words, (WORD,))
        message = self.tmp / "msg.txt"
        message.write_text(f"{WORD}\n", encoding="utf-8")
        env = clean_env(self.home)
        result = subprocess.run([sys.executable, str(SCRIPT), str(message)], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)


class BlockedWordTests(HygieneTestCase):
    def config(self):
        self.write_config({"blocked_words": [WORD, OTHER_WORD]})
        return self.load()

    def test_must_fire_case_insensitive_with_line_numbers(self) -> None:
        config = self.config()
        hits = hygiene.scan_text(f"clean\nsaid ACME-Corp today\n\n({OTHER_WORD}).", config, path="x.txt")
        self.assertEqual([(h.path, h.line_number, h.rule_kind, h.rule_index) for h in hits],
                         [("x.txt", 2, "blocked_word", 0), ("x.txt", 4, "blocked_word", 1)])

    def test_permitted_twin_substrings_inside_larger_tokens(self) -> None:
        config = self.config()
        for text in (f"{WORD}oration", f"x{WORD}", f"{WORD}2", f"2{WORD}", "acme corp", "internal-tag-9"):
            with self.subTest(text=text):
                self.assertEqual(hygiene.scan_text(text, config), [])

    def test_word_is_matched_literally_not_as_regex(self) -> None:
        self.write_config({"blocked_words": ["a.c"]})
        config = self.load()
        self.assertEqual(hygiene.scan_text("abc", config), [])
        self.assertEqual(len(hygiene.scan_text("a.c", config)), 1)

    def test_none_config_scans_nothing(self) -> None:
        self.assertEqual(hygiene.scan_text(WORD, None), [])
        self.assertEqual(hygiene.check_commit_message(WORD, None), [])
        self.assertEqual(hygiene.scan_files([], None), [])


class BlockedRegexTests(HygieneTestCase):
    def test_must_fire_and_permitted_twin(self) -> None:
        self.write_config({"blocked_regexes": [REGEX]})
        config = self.load()
        hits = hygiene.scan_text(f"ok\nsee {REGEX_HIT} now", config)
        self.assertEqual([(h.line_number, h.rule_kind, h.rule_index) for h in hits], [(2, "blocked_regex", 0)])
        for text in ("ruling-deadbee", "ruling-deadbeefff", "ruling-DEADBEEF", "a ruling was made"):
            with self.subTest(text=text):
                self.assertEqual(hygiene.scan_text(text, config), [])


class ConfigValidationTests(HygieneTestCase):
    def assert_fails_closed(self, label: str) -> None:
        with self.subTest(label=label):
            with self.assertRaises(ValueError):
                self.load()
            message = self.tmp / "msg.txt"
            message.write_text("plain message\n", encoding="utf-8")
            result = self.run_cli(str(message))
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("config error", result.stderr)
            scan = self.run_cli("--scan", str(message))
            self.assertEqual(scan.returncode, 1, scan.stderr)

    def test_invalid_states_raise_and_cli_exits_one(self) -> None:
        cases = {
            "invalid json": "{not json",
            "not an object": "[]",
            "unknown key": {"blocked_words": [WORD], "extra": []},
            "non-list field": {"blocked_words": WORD},
            "non-string entry": {"blocked_words": [1]},
            "empty entry": {"blocked_words": [""]},
            "whitespace entry": {"blocked_regexes": ["   "]},
            "invalid regex": {"blocked_regexes": ["(unclosed"]},
            "bad exempt": {"exempt_paths": [" "]},
        }
        for label, data in cases.items():
            self.write_config(data)
            self.assert_fails_closed(label)

    def test_invalid_utf8_fails_closed(self) -> None:
        self.config_path.write_bytes(b'{"blocked_words": ["\xff\xfe"]}')
        self.assert_fails_closed("invalid utf-8")

    def test_directory_path_fails_closed(self) -> None:
        self.config_path.mkdir()
        self.assert_fails_closed("directory")

    def test_broken_symlink_fails_closed(self) -> None:
        self.config_path.symlink_to(self.tmp / "missing-target.json")
        self.assert_fails_closed("broken symlink")

    def test_error_text_never_repeats_blocked_entries(self) -> None:
        self.write_config({"blocked_regexes": [f"(unclosed-{WORD}"]})
        with self.assertRaises(ValueError) as caught:
            self.load()
        self.assertNotIn(WORD, str(caught.exception))

    def real_stat_except(self, func_name: str, target: Path, error: Exception):
        real = getattr(os, func_name)

        def fake(path, *args, **kwargs):
            if str(path) == str(target):
                raise error
            return real(path, *args, **kwargs)

        return mock.patch.object(hygiene.os, func_name, side_effect=fake)

    def test_denied_lstat_or_stat_fails_closed_not_absent(self) -> None:
        self.write_config({"blocked_words": [WORD]})
        link = self.tmp / "link.json"
        link.symlink_to(self.config_path)
        cases = (
            ("lstat", self.config_path, self.config_path, PermissionError(13, "Permission denied")),
            ("lstat", self.config_path, self.config_path, NotADirectoryError(20, "Not a directory")),
            ("lstat", self.config_path, self.config_path, OSError(5, "Input/output error")),
            ("stat", link, link, PermissionError(13, "Permission denied")),
            ("stat", link, link, OSError(5, "Input/output error")),
        )
        for func_name, target, config, error in cases:
            with self.subTest(func=func_name, error=type(error).__name__):
                with self.real_stat_except(func_name, target, error):
                    with self.assertRaises(ValueError):
                        hygiene.load_hygiene_config(config, self.env)

    def test_missing_file_is_the_only_absent_state(self) -> None:
        self.assertIsNone(hygiene.load_hygiene_config(self.tmp / "nope.json", self.env))
        with self.real_stat_except("lstat", self.config_path, FileNotFoundError(2, "No such file")):
            self.assertIsNone(hygiene.load_hygiene_config(self.config_path, self.env))

    def run_main_in_process(self, *args: str) -> tuple[int, str]:
        """Run main() here, so a mock can stand in for permission bits that root ignores."""
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            code = hygiene.main(list(args))
        return code, stderr.getvalue()

    def test_unreadable_parent_directory_fails_closed(self) -> None:
        locked = self.tmp / "locked"
        locked.mkdir()
        config = self.write_config({"blocked_words": [WORD]}, locked / "blocklist.json")
        message = self.tmp / "msg.txt"
        message.write_text(f"{WORD}\n", encoding="utf-8")
        if os.geteuid() != 0:
            locked.chmod(0)
            self.addCleanup(locked.chmod, 0o700)
            with self.assertRaises(ValueError):
                hygiene.load_hygiene_config(config, self.env)
            result = self.run_cli(str(message), config=config)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("config error", result.stderr)
        else:
            denied = PermissionError(13, "Permission denied")
            with self.real_stat_except("lstat", config, denied):
                with self.assertRaises(ValueError):
                    hygiene.load_hygiene_config(config, self.env)
                code, stderr = self.run_main_in_process("--config", str(config), str(message))
            self.assertEqual(code, 1)
            self.assertIn("config error", stderr)

    def test_unreadable_config_file_fails_closed(self) -> None:
        self.write_config({"blocked_words": [WORD]})
        message = self.tmp / "msg.txt"
        message.write_text("plain message\n", encoding="utf-8")
        if os.geteuid() != 0:
            self.config_path.chmod(0)
            self.addCleanup(self.config_path.chmod, 0o600)
            with self.assertRaises(ValueError):
                self.load()
            self.assertEqual(self.run_cli(str(message)).returncode, 1)
        else:
            denied = PermissionError(13, "Permission denied")
            with mock.patch.object(hygiene.Path, "read_bytes", side_effect=denied):
                with self.assertRaises(ValueError):
                    self.load()
                code, stderr = self.run_main_in_process("--config", str(self.config_path), str(message))
            self.assertEqual(code, 1)
            self.assertIn("config error", stderr)

    def test_validation_errors_never_echo_config_text(self) -> None:
        cases = {
            "bad regex": {"blocked_regexes": [f"(?P={WORD})"]},
            "unknown key": {WORD: []},
            "malformed json": f'{{"blocked_words": ["{WORD}", ]}}',
            "malformed json with token key": f'{{{WORD}: 1}}',
            "bad word type": {"blocked_words": [WORD, 5]},
            "wrong container": [WORD],
        }
        message = self.tmp / "msg.txt"
        message.write_text("plain message\n", encoding="utf-8")
        for label, data in cases.items():
            self.write_config(data)
            with self.subTest(label=label):
                with self.assertRaises(ValueError) as caught:
                    self.load()
                self.assertNotIn(WORD, str(caught.exception))
                for args in ((str(message),), ("--scan", str(message))):
                    result = self.run_cli(*args)
                    self.assertEqual(result.returncode, 1)
                    self.assertNotIn(WORD, result.stdout + result.stderr)
        self.write_config({"blocked_regexes": [f"(?P={WORD})"]})
        with self.assertRaises(ValueError) as caught:
            self.load()
        self.assertEqual(str(caught.exception), "blocked_regexes[0] is not a valid regex")
        self.write_config({WORD: []})
        with self.assertRaises(ValueError) as caught:
            self.load()
        self.assertEqual(str(caught.exception), "hygiene config has unknown top-level key(s)")
        self.write_config("{broken")
        with self.assertRaises(ValueError) as caught:
            self.load()
        self.assertEqual(str(caught.exception), "hygiene config is not valid JSON")

    def test_absent_config_returns_none_and_cli_passes(self) -> None:
        self.assertIsNone(self.load())
        self.assertIsNone(hygiene.load_hygiene_config(self.tmp / "absent.json", self.env))
        message = self.tmp / "msg.txt"
        message.write_text(f"{WORD}\n", encoding="utf-8")
        self.assertEqual(self.run_cli(str(message)).returncode, 0)
        self.assertEqual(self.run_cli("--scan", str(message)).returncode, 0)

    def test_empty_object_is_a_valid_config_with_no_rules(self) -> None:
        self.write_config({})
        config = self.load()
        self.assertEqual(hygiene.scan_text(WORD, config), [])


class CommitMessageTests(HygieneTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.write_config({"blocked_words": [WORD], "blocked_regexes": [REGEX]})
        self.config = self.load()

    def test_comment_lines_and_scissors_tail_are_ignored(self) -> None:
        message = (f"subject line\n# comment mentions {WORD}\n\nbody is clean\n"
                   f"{SCISSORS}\n# Do not modify or remove the line above.\n"
                   f"diff --git a/f b/f\n+{WORD} {REGEX_HIT}\n")
        self.assertEqual(hygiene.check_commit_message(message, self.config), [])

    def test_diff_header_without_scissors_does_not_hide_later_lines(self) -> None:
        message = f"subject\n\ndiff --git a/f b/f\n+{WORD} added\n"
        hits = hygiene.check_commit_message(message, self.config)
        self.assertEqual([(h.line_number, h.rule_kind) for h in hits], [(4, "blocked_word")])

    def test_real_line_numbers_survive_stripped_comments(self) -> None:
        message = f"subject\n# note\n# note\nbody {REGEX_HIT}\nlast {WORD}\n"
        hits = hygiene.check_commit_message(message, self.config)
        self.assertEqual([(h.line_number, h.rule_kind) for h in hits], [(4, "blocked_regex"), (5, "blocked_word")])
        kept = hygiene.strip_commit_comments_and_scissors(message)
        self.assertEqual([number for number, _ in kept], [1, 4, 5])

    def test_scissors_needs_the_exact_marker_shape(self) -> None:
        message = f"subject\n# ---- >8\nbody {WORD}\n"
        kept = hygiene.strip_commit_comments_and_scissors(message)
        self.assertEqual([number for number, _ in kept], [1, 3])
        self.assertEqual(len(hygiene.check_commit_message(message, self.config)), 1)

    def test_hook_leaves_message_file_bytes_unchanged(self) -> None:
        message = self.tmp / "msg.txt"
        for label, text in (("block", f"subject\n\nbody {WORD}\n# trailing comment\n"),
                            ("pass", "subject\n\nbody\n# trailing comment\n")):
            with self.subTest(label=label):
                message.write_text(text, encoding="utf-8")
                before = message.read_bytes()
                mtime = message.stat().st_mtime_ns
                result = self.run_cli(str(message))
                self.assertEqual(result.returncode, 1 if label == "block" else 0, result.stderr)
                self.assertEqual(message.read_bytes(), before)
                self.assertEqual(message.stat().st_mtime_ns, mtime)

    def test_hook_reports_location_but_never_the_blocked_word(self) -> None:
        message = self.tmp / "msg.txt"
        message.write_text(f"subject\nsecond {WORD}\nthird {REGEX_HIT}\n", encoding="utf-8")
        result = self.run_cli(str(message))
        self.assertEqual(result.returncode, 1)
        self.assertIn("commit message:2: blocked_word[0]", result.stderr)
        self.assertIn("commit message:3: blocked_regex[0]", result.stderr)
        self.assertNotIn(WORD, result.stdout + result.stderr)
        self.assertNotIn(REGEX_HIT, result.stdout + result.stderr)

    def test_unreadable_message_file_exits_one(self) -> None:
        result = self.run_cli(str(self.tmp / "no-such-message.txt"))
        self.assertEqual(result.returncode, 1)
        self.assertIn("cannot read input", result.stderr)

    def test_hook_mode_needs_exactly_one_file(self) -> None:
        self.assertNotEqual(self.run_cli("a.txt", "b.txt").returncode, 0)

    def test_explicit_config_flag_beats_environment(self) -> None:
        other = self.tmp / "other.json"
        self.write_config({"blocked_words": [OTHER_WORD]}, other)
        message = self.tmp / "msg.txt"
        message.write_text(f"{WORD}\n", encoding="utf-8")
        self.assertEqual(self.run_cli("--config", str(other), str(message)).returncode, 0)
        message.write_text(f"{OTHER_WORD}\n", encoding="utf-8")
        self.assertEqual(self.run_cli("--config", str(other), str(message)).returncode, 1)


class ScanFilesTests(HygieneTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.tmp / "repo"
        (self.repo / "docs").mkdir(parents=True)
        self.dirty = self.repo / "docs" / "dirty.md"
        self.dirty.write_text(f"line one\nline two {WORD}\n", encoding="utf-8")
        self.exempt = self.repo / "docs" / "exempt.md"
        self.exempt.write_text(f"{WORD}\n", encoding="utf-8")
        self.clean = self.repo / "clean.md"
        self.clean.write_text("nothing here\n", encoding="utf-8")
        self.write_config({"blocked_words": [WORD], "exempt_paths": ["./docs/exempt.md"]})
        self.config = self.load()

    def test_exempt_path_skipped_and_others_flagged(self) -> None:
        hits = hygiene.scan_files([self.dirty, self.exempt, self.clean], self.config, repo_root=self.repo)
        self.assertEqual([(h.path, h.line_number) for h in hits], [("docs/dirty.md", 2)])

    def test_without_exemption_the_same_file_is_flagged(self) -> None:
        self.write_config({"blocked_words": [WORD]})
        hits = hygiene.scan_files([self.exempt], self.load(), repo_root=self.repo)
        self.assertEqual([h.path for h in hits], ["docs/exempt.md"])

    def test_binary_files_are_skipped_and_text_is_scanned_fully(self) -> None:
        binary = self.repo / "blob.bin"
        binary.write_bytes(b"\x00\x01" + WORD.encode())
        late = self.repo / "late.txt"
        late.write_text("filler\n" * 5000 + f"{WORD}\n", encoding="utf-8")
        hits = hygiene.scan_files([binary, late], self.config, repo_root=self.repo)
        self.assertEqual([(h.path, h.line_number) for h in hits], [("late.txt", 5001)])

    def test_cli_scan_mode_prints_location_only(self) -> None:
        result = self.run_cli("--scan", "--repo-root", str(self.repo), str(self.dirty), str(self.exempt),
                              str(self.clean))
        self.assertEqual(result.returncode, 1)
        self.assertIn("docs/dirty.md:2: blocked_word[0]", result.stderr)
        self.assertNotIn("exempt.md", result.stderr)
        self.assertNotIn(WORD, result.stdout + result.stderr)

    def test_cli_scan_clean_files_exit_zero(self) -> None:
        result = self.run_cli("--scan", "--repo-root", str(self.repo), str(self.exempt), str(self.clean))
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_cli_scan_missing_file_exits_one(self) -> None:
        result = self.run_cli("--scan", str(self.repo / "missing.md"))
        self.assertEqual(result.returncode, 1)


class RealGitTests(HygieneTestCase):
    def git(self, cwd: Path, *args: str, env: dict[str, str] | None = None, check: bool = True):
        result = subprocess.run(["git", *args], cwd=cwd, env=env or self.git_env, capture_output=True, text=True)
        if check and result.returncode != 0:
            self.fail(f"git {' '.join(args)} failed: {result.stderr}")
        return result

    def setUp(self) -> None:
        super().setUp()
        self.write_config({"blocked_words": [WORD]})
        self.git_env = clean_env(self.home, self.config_path)
        self.main = self.tmp / "main"
        self.main.mkdir()
        self.git(self.main, "init", "-q", "-b", "main")
        self.git(self.main, "commit", "-q", "--allow-empty", "-m", "initial plain commit")
        self.linked = self.tmp / "linked"
        self.git(self.main, "worktree", "add", "-q", "-b", "side", str(self.linked))

    def install_hook(self, checkout: Path) -> Path:
        raw = self.git(checkout, "rev-parse", "--git-path", "hooks/commit-msg").stdout.strip()
        hook = Path(raw) if os.path.isabs(raw) else checkout / raw
        hook.parent.mkdir(parents=True, exist_ok=True)
        hook.symlink_to(SCRIPT)
        return hook

    def commit(self, checkout: Path, message: str, env: dict[str, str] | None = None):
        return self.git(checkout, "commit", "-q", "--allow-empty", "-m", message, env=env, check=False)

    def assert_enforced_in_both(self) -> None:
        for checkout in (self.main, self.linked):
            with self.subTest(checkout=checkout.name):
                blocked = self.commit(checkout, f"mentions {WORD} in the body")
                self.assertNotEqual(blocked.returncode, 0)
                self.assertNotIn(WORD, blocked.stderr)
                self.assertIn("blocked_word[0]", blocked.stderr)
                clean = self.commit(checkout, "plain English change")
                self.assertEqual(clean.returncode, 0, clean.stderr)

    def test_default_hooks_dir_is_shared_by_main_and_linked_worktree(self) -> None:
        hook = self.install_hook(self.main)
        linked_raw = self.git(self.linked, "rev-parse", "--git-path", "hooks/commit-msg").stdout.strip()
        linked_hook = Path(linked_raw) if os.path.isabs(linked_raw) else self.linked / linked_raw
        self.assertEqual(linked_hook.parent.resolve(), hook.parent.resolve())
        self.assert_enforced_in_both()

    def test_absent_config_allows_commits(self) -> None:
        self.install_hook(self.main)
        env = clean_env(self.home, self.tmp / "no-such-config.json")
        for checkout in (self.main, self.linked):
            with self.subTest(checkout=checkout.name):
                result = self.commit(checkout, f"mentions {WORD} but no config exists", env=env)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_malformed_config_blocks_commits(self) -> None:
        self.install_hook(self.main)
        self.write_config("{broken")
        for checkout in (self.main, self.linked):
            with self.subTest(checkout=checkout.name):
                result = self.commit(checkout, "plain English change")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("config error", result.stderr)

    def test_custom_hooks_path_is_respected(self) -> None:
        hooks_dir = self.tmp / "custom-hooks"
        hooks_dir.mkdir()
        self.git(self.main, "config", "core.hooksPath", str(hooks_dir))
        raw = self.git(self.linked, "rev-parse", "--git-path", "hooks/commit-msg").stdout.strip()
        self.assertEqual(Path(raw), hooks_dir / "commit-msg")
        self.install_hook(self.main)
        self.assertTrue((hooks_dir / "commit-msg").is_symlink())
        self.assert_enforced_in_both()


if __name__ == "__main__":
    unittest.main()
