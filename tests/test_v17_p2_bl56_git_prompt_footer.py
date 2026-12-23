"""BL-56: the opt-in, bounded, read-only Git footer for prompt hooks."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from pitloop import harness_hooks
from pitloop.active_override import build_override_from_args, save_active_override
from pitloop.config import load_config, save_config
from pitloop.schema import SQLITE_DDL
from pitloop.state_machine import list_planner_waits_from_connection, set_planner_wait
from pitloop.universal_hook import _build_git_prompt_footer, handle_universal_hook

GIT = shutil.which("git") or "git"
CLEAN_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
}
STUB_FOOTER = "[git: branch=main head=abc1234 unpushed=1 dirty=2]"
RUN = "pitloop.universal_hook.subprocess.run"
BUILD = "pitloop.universal_hook._build_git_prompt_footer"


def git(path, *args):
    return subprocess.run(
        [GIT, "-C", str(path), *args], capture_output=True, text=True, check=True,
    ).stdout.strip()


class IsolatedCase(unittest.TestCase):
    """A private directory and an environment with no inherited Git or Pitloop settings."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="git-footer-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        env = {name: value for name, value in os.environ.items()
               if not name.startswith(("GIT_", "PITLOOP_", "OCX_", "HERDR_", "CLAUDE_"))}
        env.update(CLEAN_GIT_ENV)
        env["PITLOOP_PROFILES_PATH"] = str(self.root / "profiles.toml")
        env["OCX_CONFIG_PATH"] = str(self.root / "config.json")
        env["OCX_MODELS_PATH"] = str(self.root / "models.toml")
        patcher = patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_config(self, hooks=None):
        path = self.root / "config.json"
        path.write_text(json.dumps({} if hooks is None else {"hooks": hooks}), encoding="utf-8")
        return path

    def make_repo(self, name="repo", *, upstream=True):
        repo = self.root / name
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        git(repo, "config", "commit.gpgsign", "false")
        (repo / "a.txt").write_text("one\n", encoding="utf-8")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "initial")
        if upstream:
            remote = self.root / f"{name}.git"
            subprocess.run([GIT, "init", "-q", "--bare", str(remote)], check=True, capture_output=True)
            git(repo, "remote", "add", "origin", str(remote))
            git(repo, "push", "-q", "-u", "origin", "main")
        return repo


class ConfigTests(IsolatedCase):
    def test_old_config_without_the_key_stays_off_and_omits_it(self):
        for hooks in (None, {"enabled": True}, {"rollover_enabled": False}):
            with self.subTest(hooks=hooks):
                config = load_config(self.write_config(hooks))
                self.assertIs(config.hooks.git_prompt_footer, False)
                self.assertNotIn("git_prompt_footer", config.to_dict().get("hooks", {}))

    def test_enabled_key_loads_and_round_trips(self):
        config = load_config(self.write_config({"git_prompt_footer": True}))
        self.assertIs(config.hooks.git_prompt_footer, True)
        self.assertEqual(config.to_dict()["hooks"],
                         {"enabled": True, "rollover_enabled": True, "git_prompt_footer": True})
        saved = save_config(config, self.root / "saved" / "config.json")
        self.assertIs(load_config(saved).hooks.git_prompt_footer, True)

    def test_explicit_false_loads(self):
        config = load_config(self.write_config({"git_prompt_footer": False}))
        self.assertIs(config.hooks.git_prompt_footer, False)
        self.assertNotIn("hooks", config.to_dict())

    def test_non_boolean_values_are_rejected(self):
        for value in ("yes", 1, None):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ValueError, "hooks.git_prompt_footer must be a boolean"):
                    load_config(self.write_config({"git_prompt_footer": value}))


class FooterProbeTests(IsolatedCase):
    def test_clean_synced_repository(self):
        repo = self.make_repo()
        sha = git(repo, "rev-parse", "--short", "HEAD")
        self.assertEqual(_build_git_prompt_footer(repo, timeout_sec=30),
                         f"[git: branch=main head={sha} unpushed=0 dirty=0]")

    def test_unpushed_commits_and_dirty_files(self):
        repo = self.make_repo()
        for number in (1, 2):
            (repo / f"commit{number}.txt").write_text("x\n", encoding="utf-8")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", f"local {number}")
        (repo / "a.txt").write_text("changed\n", encoding="utf-8")
        (repo / "untracked.txt").write_text("new\n", encoding="utf-8")
        sha = git(repo, "rev-parse", "--short", "HEAD")
        self.assertEqual(_build_git_prompt_footer(repo, timeout_sec=30),
                         f"[git: branch=main head={sha} unpushed=2 dirty=2]")

    def test_silent_without_a_usable_upstream_or_repository(self):
        plain = self.root / "plain"
        plain.mkdir()
        unborn = self.root / "unborn"
        unborn.mkdir()
        git(unborn, "init", "-q", "-b", "main")
        detached = self.make_repo("detached")
        git(detached, "checkout", "-q", "--detach")
        local_only = self.make_repo("local-only", upstream=False)
        for path in (local_only, plain, unborn, detached, self.root / "missing"):
            with self.subTest(path=path.name), patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.root)}):
                self.assertIsNone(_build_git_prompt_footer(path, timeout_sec=30))

    def test_timeout_and_os_errors_are_silent(self):
        for error in (subprocess.TimeoutExpired("git", 1.5), FileNotFoundError("git"), OSError("boom")):
            with self.subTest(error=type(error).__name__), patch(RUN, side_effect=error):
                self.assertIsNone(_build_git_prompt_footer(self.root))

    def test_any_failing_git_call_is_silent(self):
        for failing in range(4):
            results = [subprocess.CompletedProcess([], 1 if index == failing else 0, "1\n", "")
                       for index in range(4)]
            with self.subTest(failing=failing), patch(RUN, side_effect=results):
                self.assertIsNone(_build_git_prompt_footer(self.root))

    def test_every_call_is_lock_free_and_shares_one_deadline(self):
        done = subprocess.CompletedProcess([], 0, "1\n", "")
        clock = [100.0, 100.0, 100.4, 100.8, 101.2]  # entry, then one reading before each call
        with patch("pitloop.universal_hook.time.monotonic", side_effect=clock), \
                patch(RUN, return_value=done) as run:
            self.assertIsNotNone(_build_git_prompt_footer(self.root, timeout_sec=1.5))
        self.assertEqual(run.call_count, 4)
        for call in run.call_args_list:
            self.assertEqual(call.args[0][:2], ["git", "--no-optional-locks"])
        timeouts = [call.kwargs["timeout"] for call in run.call_args_list]
        for actual, expected in zip(timeouts, (1.5, 1.1, 0.7, 0.3)):
            self.assertAlmostEqual(actual, expected)

    def test_exhausted_deadline_stops_further_calls(self):
        done = subprocess.CompletedProcess([], 0, "1\n", "")
        with patch("pitloop.universal_hook.time.monotonic", side_effect=[100.0, 100.0, 101.5]), \
                patch(RUN, return_value=done) as run:
            self.assertIsNone(_build_git_prompt_footer(self.root, timeout_sec=1.5))
        self.assertEqual(run.call_count, 1)

    def test_status_probe_leaves_a_stat_dirty_index_alone(self):
        repo = self.make_repo()
        target = repo / "a.txt"
        info = os.stat(target)
        os.utime(target, ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000))
        index = repo / ".git" / "index"
        before = (index.read_bytes(), os.stat(index).st_ino, os.stat(index).st_mtime_ns)
        self.assertIsNotNone(_build_git_prompt_footer(repo, timeout_sec=30))
        self.assertEqual((index.read_bytes(), os.stat(index).st_ino, os.stat(index).st_mtime_ns), before)


class HookCase(IsolatedCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.state_dir = self.root / "rollover"
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        with closing(sqlite3.connect(self.db)) as connection:
            connection.executescript(SQLITE_DDL)
        self.state.write_text(json.dumps({"version": 1, "counts": {}, "tasks": []}), encoding="utf-8")
        self.env = {"OCX_STATE_PATH": str(self.state), "PITLOOP_PROFILES_PATH": str(self.root / "profiles.toml")}
        self.config = self.write_config({"git_prompt_footer": True})

    def call(self, event, harness="claude", *, env=None, session_id="s1", **kwargs):
        payload = ({"conversationId": session_id, "workspacePaths": [str(self.repo)]} if harness == "agy"
                   else {"session_id": session_id, "cwd": str(self.repo)})
        _, response = handle_universal_hook(
            event, payload, harness=harness, env=self.env if env is None else env,
            config_path=self.config, db_path=self.db, state_dir=self.state_dir, spawn_clear=False, **kwargs)
        return response

    def footer(self):
        sha = git(self.repo, "rev-parse", "--short", "HEAD")
        return f"[git: branch=main head={sha} unpushed=0 dirty=0]"


class UserPromptSubmitTests(HookCase):
    def waits(self):
        with closing(sqlite3.connect(self.db)) as connection:
            return list_planner_waits_from_connection(connection)

    def test_claude_and_codex_receive_the_footer_and_the_wait_still_clears(self):
        env = {**self.env, "HERDR_PANE_ID": "w1:p1"}
        for harness in ("claude", "codex"):
            with self.subTest(harness=harness):
                with closing(sqlite3.connect(self.db)) as connection:
                    set_planner_wait(connection, pane_id="w1:p1", planner_name="planner", reason="r")
                self.assertEqual(len(self.waits()), 1)
                response = self.call("user-prompt-submit", harness, env=env)
                self.assertEqual(response, {"hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit", "additionalContext": self.footer()}})
                self.assertEqual(self.waits(), [])

    def test_executor_receives_the_footer(self):
        response = self.call("user-prompt-submit", env={**self.env, "OCX_ROLE": "executor"})
        self.assertEqual(response["hookSpecificOutput"]["additionalContext"], self.footer())

    def test_no_upstream_returns_an_empty_response(self):
        self.repo = self.make_repo("local-only", upstream=False)
        self.assertEqual(self.call("user-prompt-submit"), {})

    def test_non_git_directory_returns_an_empty_response(self):
        self.repo = self.root / "plain"
        self.repo.mkdir()
        with patch.dict(os.environ, {"GIT_CEILING_DIRECTORIES": str(self.root)}):
            self.assertEqual(self.call("user-prompt-submit"), {})

    def test_probe_failures_return_an_empty_response(self):
        real_run = subprocess.run
        for error in (subprocess.TimeoutExpired("git", 1.5), OSError("boom")):
            def run(command, *args, **kwargs):
                if "--no-optional-locks" in command:
                    raise error
                return real_run(command, *args, **kwargs)

            with self.subTest(error=type(error).__name__), patch(RUN, side_effect=run):
                self.assertEqual(self.call("user-prompt-submit"), {})


class GateTests(HookCase):
    def assert_silent(self, env=None):
        real_run = subprocess.run
        probes = []

        def run(command, *args, **kwargs):
            if "--no-optional-locks" in command or "rev-list" in command:
                probes.append(command)
            return real_run(command, *args, **kwargs)

        for event, harness in (("user-prompt-submit", "claude"), ("user-prompt-submit", "codex"),
                               ("pre-invocation", "agy")):
            with self.subTest(event=event, harness=harness), patch(BUILD) as build, patch(RUN, side_effect=run):
                self.assertEqual(self.call(event, harness, env=env), {})
                build.assert_not_called()
        self.assertEqual(probes, [])

    def test_footer_flag_off(self):
        for hooks in ({"git_prompt_footer": False}, {}):
            with self.subTest(hooks=hooks):
                self.config = self.write_config(hooks)
                self.assert_silent()

    def test_hooks_disabled(self):
        self.config = self.write_config({"enabled": False, "git_prompt_footer": True})
        self.assert_silent()

    def test_delegate_never_receives_the_footer(self):
        self.assert_silent(env={**self.env, "OCX_ROLE": "delegate"})


class AgyPreInvocationTests(HookCase):
    @staticmethod
    def texts(response):
        return [step["systemMessage"]["systemMessage"] for step in response["injectSteps"]]

    def test_footer_alone(self):
        self.assertEqual(self.call("pre-invocation", "agy"),
                         {"injectSteps": [{"systemMessage": {"systemMessage": self.footer()}}]})

    def test_native_event_spellings_receive_the_footer(self):
        for event in ("PreInvocation", "pre_invocation"):
            with self.subTest(event=event):
                self.assertEqual(self.texts(self.call(event, "agy")), [self.footer()])

    def test_session_start_is_not_a_pre_invocation(self):
        with patch(BUILD) as build:
            self.call("session-start", "agy")
        build.assert_not_called()

    def test_footer_works_with_rollover_disabled(self):
        self.config = self.write_config({"rollover_enabled": False, "git_prompt_footer": True})
        with patch("pitloop.universal_hook.harness_hooks.handle_rollover_event") as rollover:
            self.assertEqual(self.texts(self.call("pre-invocation", "agy")), [self.footer()])
        rollover.assert_not_called()

    def test_existing_steps_are_kept_and_the_footer_budget_is_reserved(self):
        handoff = {"injectSteps": [{"systemMessage": {"systemMessage": "HANDOFF BODY"}}]}
        with patch("pitloop.universal_hook.harness_hooks.handle_rollover_event", return_value=handoff) as rollover, \
                patch(BUILD, return_value=STUB_FOOTER):
            self.assertEqual(self.texts(self.call("pre-invocation", "agy")), ["HANDOFF BODY", STUB_FOOTER])
        self.assertEqual(rollover.call_args.kwargs["max_session_start_chars"],
                         harness_hooks._SESSION_START_MAX_CHARS - len(STUB_FOOTER))

    def test_override_handoff_and_footer_stay_under_the_cap(self):
        override_path = self.root / "override.json"
        save_active_override(
            build_override_from_args("codex", ttl="never"), override_path)
        handoff = self.root / "handoff.md"
        handoff.write_text(
            "## Locked rulings\nRULING-ALPHA keep the schema stable.\n\n" + "filler line of detail\n" * 700
            + "## Next three actions\n1. FIRST-ACTION run the suite\n2. SECOND-ACTION commit", encoding="utf-8")
        harness_hooks._stage_pending_handoff(
            pending_dir=harness_hooks.default_pending_rollover_dir(self.state_dir), harness="agy",
            cwd=str(self.repo), pane_id="", handoff_path=handoff, session_id="old")
        texts = self.texts(self.call("pre-invocation", "agy", override_path=override_path))
        self.assertEqual(len(texts), 3)
        self.assertIn("Pitloop override active", texts[0])
        self.assertIn("RULING-ALPHA", texts[1])
        self.assertIn("2. SECOND-ACTION commit", texts[1])
        self.assertEqual(texts[2], self.footer())
        total = sum(map(len, texts))
        self.assertLessEqual(total, harness_hooks._SESSION_START_MAX_CHARS)
        # Close enough to the cap that an unreserved footer would have pushed it over.
        self.assertGreater(total, harness_hooks._SESSION_START_MAX_CHARS - len(self.footer()))


if __name__ == "__main__":
    unittest.main()
