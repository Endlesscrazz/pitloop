"""P5c-A M03: unified PITLOOP_* / OCX_* setting resolution, toggle canonicalisation,
worker/pool parity and CLI startup refusal.

Offline proof only: fake subprocess runners and temp directories, no live Herdr pane, no network.
Covers the five states (old-only, new-only, equal, conflicting, unset), safety-wins notify disable,
canonical "1"/"0" toggles for legacy readers, and stop-before-side-effects for conflicts.
Planner-notify and hook-internals tests belong to P5c-B.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest import mock

from types import SimpleNamespace

from ocx import cli, config, schema, universal_hook, verify_slot
from ocx.adapters import ClaudeAdapter, build_worker_env
from ocx.backends import BackendError, ExecutorPoolBackend, _checked_setting_env
from ocx.contracts import TaskContract

SECRET_A = "/zz-secret-value-a/data"
SECRET_B = "/zz-secret-value-b/data"
SAMPLES = {  # one pair of distinct values per setting kind
    "path": (SECRET_A, SECRET_B),
    "identity": ("secret-id-a", "secret-id-b"),
    "policy": ("111", "222"),
}
PLANNER_PANE = "w9:p1"
TOGGLES = ("DISABLE_AUTO_SYNC", "DISABLE_HERDR_LABEL_LOOKUP", "DISABLE_VERIFY_SLOT")
TRUE_SPELLINGS = ("1", "true", "yes", "on", "TRUE", "On")
FALSE_SPELLINGS = ("0", "false", "no", "off", "FALSE", "Off")


def _clean_environ() -> dict[str, str]:
    """A copy of os.environ with every setting name and live address removed."""
    drop = {prefix + suffix for suffix in config.SETTINGS for prefix in ("PITLOOP_", "OCX_")}
    drop |= {"PITLOOP_SETTINGS_MIRRORED", "PITLOOP_PROFILE", "HERDR_PANE_ID", "HERDR_SESSION", "TMUX", "TMUX_PANE"}
    return {name: value for name, value in os.environ.items() if name not in drop}


class IsolatedCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        patcher = mock.patch.dict(os.environ, _clean_environ(), clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        config.reset_legacy_setting_warnings()
        self.addCleanup(config.reset_legacy_setting_warnings)

    def stderr_of(self, func, *args, **kwargs):
        buffer = io.StringIO()
        with contextlib.redirect_stderr(buffer):
            result = func(*args, **kwargs)
        return result, buffer.getvalue()

    def run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(argv)
        return code, stdout.getvalue(), stderr.getvalue()


class FiveStateResolverTests(IsolatedCase):
    def non_toggles(self):
        return [(suffix, kind) for suffix, kind in config.SETTINGS.items() if kind in SAMPLES]

    def test_unset_returns_none_and_is_silent(self) -> None:
        for suffix in config.SETTINGS:
            with self.subTest(suffix=suffix):
                value, err = self.stderr_of(config.resolve_setting, suffix, {})
                self.assertIsNone(value)
                self.assertEqual(err, "")

    def test_new_only_uses_value_without_warning(self) -> None:
        for suffix, kind in self.non_toggles():
            with self.subTest(suffix=suffix):
                value, err = self.stderr_of(config.resolve_setting, suffix, {"PITLOOP_" + suffix: SAMPLES[kind][0]})
                self.assertEqual(value, SAMPLES[kind][0])
                self.assertEqual(err, "")

    def test_old_only_uses_value_with_one_warning_and_no_value_leak(self) -> None:
        for suffix, kind in self.non_toggles():
            with self.subTest(suffix=suffix):
                config.reset_legacy_setting_warnings()
                env = {"OCX_" + suffix: SAMPLES[kind][0]}
                value, err = self.stderr_of(config.resolve_setting, suffix, env)
                self.assertEqual(value, SAMPLES[kind][0])
                self.assertEqual(err.count("OCX_" + suffix), 1)
                self.assertIn("PITLOOP_" + suffix, err)
                self.assertNotIn(SAMPLES[kind][0], err)
                _, again = self.stderr_of(config.resolve_setting, suffix, env)
                self.assertEqual(again, "", "the warning is once per process per name")

    def test_equal_is_accepted_and_warns_about_the_legacy_name_only(self) -> None:
        for suffix, kind in self.non_toggles():
            with self.subTest(suffix=suffix):
                config.reset_legacy_setting_warnings()
                same = SAMPLES[kind][0]
                value, err = self.stderr_of(
                    config.resolve_setting, suffix, {"PITLOOP_" + suffix: same, "OCX_" + suffix: same})
                self.assertEqual(value, same)
                self.assertIn("OCX_" + suffix, err)
                self.assertNotIn(same, err)

    def test_equal_paths_compare_after_normalisation(self) -> None:
        env = {"PITLOOP_DB_PATH": "/tmp/a/../a/ocx.db", "OCX_DB_PATH": "/tmp/a/ocx.db"}
        value, _ = self.stderr_of(config.resolve_setting, "DB_PATH", env)
        self.assertEqual(Path(value).name, "ocx.db")
        home = {"PITLOOP_DB_PATH": "~/x.db", "OCX_DB_PATH": str(Path("~/x.db").expanduser())}
        self.stderr_of(config.resolve_setting, "DB_PATH", home)

    def test_conflict_refuses_naming_both_variables_and_no_value(self) -> None:
        for suffix, kind in self.non_toggles():
            with self.subTest(suffix=suffix):
                env = {"PITLOOP_" + suffix: SAMPLES[kind][0], "OCX_" + suffix: SAMPLES[kind][1]}
                with self.assertRaises(config.SettingConflictError) as caught:
                    config.resolve_setting(suffix, env)
                message = str(caught.exception)
                self.assertIn("PITLOOP_" + suffix, message)
                self.assertIn("OCX_" + suffix, message)
                for secret in SAMPLES[kind]:
                    self.assertNotIn(secret, message)
                with self.assertRaises(config.SettingConflictError):
                    config.check_settings(env)

    def test_blank_values_count_as_unset(self) -> None:
        env = {"PITLOOP_DB_PATH": "  ", "OCX_DB_PATH": SECRET_A}
        value, _ = self.stderr_of(config.resolve_setting, "DB_PATH", env)
        self.assertEqual(value, SECRET_A)

    def test_schema_paths_follow_the_unified_resolver(self) -> None:
        cases = (
            ("DB_PATH", schema.default_db_path), ("STATE_PATH", schema.default_state_path),
            ("LOGS_DIR", schema.default_logs_dir), ("DIAGNOSTICS_PATH", schema.default_diagnostics_path),
            ("CONFIG_PATH", config.default_config_path),
        )
        for suffix, func in cases:
            with self.subTest(suffix=suffix):
                target = str(self.root / suffix.lower())
                with mock.patch.dict(os.environ, {"PITLOOP_" + suffix: target}):
                    self.assertEqual(func(), Path(target))
                with mock.patch.dict(os.environ, {"OCX_" + suffix: target}):
                    self.assertEqual(self.stderr_of(func)[0], Path(target))
                with mock.patch.dict(os.environ, {"PITLOOP_" + suffix: target, "OCX_" + suffix: target + "x"}):
                    with self.assertRaises(config.SettingConflictError):
                        func()

    def test_models_path_is_resolved_for_load_config(self) -> None:
        cfg_path = self.root / "config.json"
        cfg_path.write_text("{}", encoding="utf-8")
        with mock.patch.dict(os.environ, {"PITLOOP_MODELS_PATH": str(self.root / "a.toml"),
                                          "OCX_MODELS_PATH": str(self.root / "b.toml")}):
            with self.assertRaises(config.SettingConflictError):
                config.load_config(cfg_path)


class DisableToggleTests(IsolatedCase):
    NOTIFY = "DISABLE_PLANNER_NOTIFY"
    OTHERS = TOGGLES
    MIXES = (  # (PITLOOP_ value, OCX_ value, expected "disabled")
        (None, None, False), ("1", None, True), (None, "1", True), ("0", "1", True), ("1", "0", True),
        ("true", "false", True), ("false", "yes", True), ("off", "on", True), ("0", "0", False),
        ("false", None, False), (None, "no", False),
    )

    @staticmethod
    def pair(suffix, new, old):
        env = {}
        if new is not None:
            env["PITLOOP_" + suffix] = new
        if old is not None:
            env["OCX_" + suffix] = old
        return env

    def test_either_name_disables_and_neither_can_undo_the_other(self) -> None:
        # Safety-wins is for DISABLE_PLANNER_NOTIFY only: a disagreeing notify pair never raises.
        for new, old, expected in self.MIXES:
            with self.subTest(new=new, old=old):
                env = self.pair(self.NOTIFY, new, old)
                self.assertIs(config.setting_disabled(self.NOTIFY, env), expected)
                config.check_settings(env)

    def test_other_toggles_refuse_a_disagreeing_pair_instead_of_safety_wins(self) -> None:
        for suffix in self.OTHERS:
            for new, old, _ in self.MIXES:
                disagree = new is not None and old is not None and (
                    (new in ("1", "true", "yes", "on")) != (old in ("1", "true", "yes", "on")))
                with self.subTest(suffix=suffix, new=new, old=old):
                    env = self.pair(suffix, new, old)
                    if disagree:
                        for call in (lambda: config.setting_disabled(suffix, env),
                                     lambda: config.resolve_setting(suffix, env),
                                     lambda: config.check_settings(env)):
                            with self.assertRaises(config.SettingConflictError) as caught:
                                call()
                            self.assertIn("PITLOOP_" + suffix, str(caught.exception))
                            self.assertIn("OCX_" + suffix, str(caught.exception))
                    else:
                        self.stderr_of(config.check_settings, env)
                        self.assertIs(self.stderr_of(config.setting_disabled, suffix, env)[0],
                                      new in ("1", "true", "yes", "on") or old in ("1", "true", "yes", "on"))

    def test_other_toggles_accept_equal_spellings_and_warn_about_the_legacy_name(self) -> None:
        for suffix in self.OTHERS:
            for on_new, on_old in (("1", "true"), ("yes", "on"), ("TRUE", "1")):
                with self.subTest(suffix=suffix, on=(on_new, on_old)):
                    config.reset_legacy_setting_warnings()
                    env = self.pair(suffix, on_new, on_old)
                    disabled, err = self.stderr_of(config.setting_disabled, suffix, env)
                    self.assertTrue(disabled)
                    self.assertIn("OCX_" + suffix, err)
            for off_new, off_old in (("0", "false"), ("no", "off")):
                with self.subTest(suffix=suffix, off=(off_new, off_old)):
                    self.assertFalse(self.stderr_of(config.setting_disabled, suffix, self.pair(suffix, off_new, off_old))[0])

    def test_compat_layer_forces_both_names_on_when_either_disables(self) -> None:
        env = {"PITLOOP_DISABLE_PLANNER_NOTIFY": "1", "OCX_DISABLE_PLANNER_NOTIFY": "0"}
        self.stderr_of(config.apply_setting_compat, env)
        # The legacy name is forced on; the PITLOOP_ name is never rewritten.
        self.assertEqual((env["PITLOOP_DISABLE_PLANNER_NOTIFY"], env["OCX_DISABLE_PLANNER_NOTIFY"]), ("1", "1"))
        env = {"PITLOOP_DISABLE_AUTO_SYNC": "true"}
        config.apply_setting_compat(env)
        self.assertEqual(config.setting_disabled("DISABLE_AUTO_SYNC", env), True)
        self.assertEqual(env["OCX_DISABLE_AUTO_SYNC"], "1")  # mirrored in canonical form for legacy readers
        # Legacy-only disable: the PITLOOP_ name is not written back into the process environment.
        env = {"OCX_DISABLE_PLANNER_NOTIFY": "1"}
        self.stderr_of(config.apply_setting_compat, env)
        self.assertNotIn("PITLOOP_DISABLE_PLANNER_NOTIFY", env)
        # A conflicting non-notify toggle stops the compat layer before anything is mirrored.
        env = {"PITLOOP_DISABLE_VERIFY_SLOT": "1", "OCX_DISABLE_VERIFY_SLOT": "0"}
        with self.assertRaises(config.SettingConflictError):
            config.apply_setting_compat(env)
        self.assertEqual(env, {"PITLOOP_DISABLE_VERIFY_SLOT": "1", "OCX_DISABLE_VERIFY_SLOT": "0"})


class ToggleCanonicalisationTests(IsolatedCase):
    """#237 Blocker 2: legacy readers that test == "1" see the same answer as setting_disabled()."""

    PANE = {"HERDR_PANE_ID": "w3:p1", "PATH": "/x"}

    def pane_label_runs(self, env: dict[str, str]) -> mock.Mock:
        """Call the real legacy consumer with a fake subprocess runner; return that runner."""
        runner = mock.Mock(return_value=mock.Mock(stdout=json.dumps({"label": "prod-planner"})))
        with mock.patch("shutil.which", return_value="/x/herdr"), mock.patch("subprocess.run", runner):
            label = universal_hook._herdr_pane_label(env)
        runner.label = label
        return runner

    def assert_matches_setting_disabled(self, env: dict[str, str], suffix: str = "DISABLE_HERDR_LABEL_LOOKUP") -> None:
        disabled = config.setting_disabled(suffix, env, warn=False)
        runner = self.pane_label_runs(env)
        if disabled:
            runner.assert_not_called()
            self.assertEqual(runner.label, "")
        else:
            runner.assert_called_once()
            self.assertEqual(runner.label, "prod-planner")

    def compat(self, native=None, legacy=None, **extra: str) -> dict[str, str]:
        env = dict(self.PANE, **extra)
        if native is not None:
            env["PITLOOP_DISABLE_HERDR_LABEL_LOOKUP"] = native
        if legacy is not None:
            env["OCX_DISABLE_HERDR_LABEL_LOOKUP"] = legacy
        self.stderr_of(config.apply_setting_compat, env)
        return env

    def test_positive_control_old_consumer_needs_the_canonical_value(self) -> None:
        # The consumer compares to "1"; a raw "true" would not suppress it. This pins why canonicalising matters.
        self.pane_label_runs({**self.PANE, "OCX_DISABLE_HERDR_LABEL_LOOKUP": "true"}).assert_called_once()
        self.pane_label_runs({**self.PANE, "OCX_DISABLE_HERDR_LABEL_LOOKUP": "1"}).assert_not_called()

    def test_native_true_spellings_suppress_the_herdr_launch(self) -> None:
        for spelling in TRUE_SPELLINGS:
            with self.subTest(spelling=spelling):
                env = self.compat(native=spelling)
                self.assertEqual(env["OCX_DISABLE_HERDR_LABEL_LOOKUP"], "1")
                self.assert_matches_setting_disabled(env)
                self.pane_label_runs(env).assert_not_called()

    def test_native_false_spellings_keep_the_lookup_on_and_mirror_zero(self) -> None:
        for spelling in FALSE_SPELLINGS:
            with self.subTest(spelling=spelling):
                env = self.compat(native=spelling)
                self.assertEqual(env["OCX_DISABLE_HERDR_LABEL_LOOKUP"], "0")
                self.assert_matches_setting_disabled(env)
                self.pane_label_runs(env).assert_called_once()

    def test_accepted_equal_pairs_with_mixed_spellings_suppress_identically(self) -> None:
        for native, legacy in (("1", "true"), ("true", "1"), ("yes", "on"), ("on", "TRUE"), ("TRUE", "yes")):
            with self.subTest(native=native, legacy=legacy):
                env = self.compat(native=native, legacy=legacy)
                self.assertEqual(env["OCX_DISABLE_HERDR_LABEL_LOOKUP"], "1")
                self.assertEqual(env["PITLOOP_DISABLE_HERDR_LABEL_LOOKUP"], native, "the PITLOOP_ name is never rewritten")
                self.assert_matches_setting_disabled(env)
                self.pane_label_runs(env).assert_not_called()
        for native, legacy in (("0", "false"), ("no", "off"), ("false", "0")):
            with self.subTest(native=native, legacy=legacy):
                env = self.compat(native=native, legacy=legacy)
                self.assertEqual(env["OCX_DISABLE_HERDR_LABEL_LOOKUP"], "0")
                self.assert_matches_setting_disabled(env)

    def test_legacy_only_non_canonical_values_are_rewritten_for_the_consumer(self) -> None:
        for spelling in ("true", "yes", "on", "TRUE"):
            with self.subTest(spelling=spelling):
                config.reset_legacy_setting_warnings()
                env = self.compat(legacy=spelling)
                self.assertEqual(env["OCX_DISABLE_HERDR_LABEL_LOOKUP"], "1")
                self.assertNotIn("PITLOOP_DISABLE_HERDR_LABEL_LOOKUP", env)
                self.assert_matches_setting_disabled(env)
        for spelling in ("false", "no", "off"):
            with self.subTest(spelling=spelling):
                env = self.compat(legacy=spelling)
                self.assertEqual(env["OCX_DISABLE_HERDR_LABEL_LOOKUP"], "0")
                self.assert_matches_setting_disabled(env)

    def test_worker_setting_env_canonicalises_too(self) -> None:
        for native, legacy, expected in (
                ("true", None, "1"), ("yes", None, "1"), ("on", None, "1"), ("1", "true", "1"),
                (None, "true", "1"), (None, "ON", "1"), ("false", None, "0"), ("0", "false", "0"), (None, "no", "0")):
            with self.subTest(native=native, legacy=legacy):
                source = dict(self.PANE)
                if native is not None:
                    source["PITLOOP_DISABLE_HERDR_LABEL_LOOKUP"] = native
                if legacy is not None:
                    source["OCX_DISABLE_HERDR_LABEL_LOOKUP"] = legacy
                worker = config.worker_setting_env(source)
                self.assertEqual(worker["OCX_DISABLE_HERDR_LABEL_LOOKUP"], expected)
                self.assertEqual(worker["PITLOOP_DISABLE_HERDR_LABEL_LOOKUP"], native or expected)
                self.assert_matches_setting_disabled(worker)
                self.assertEqual(self.pane_label_runs(worker).called, expected == "0")

    def test_other_toggles_are_canonical_for_compat_and_worker_env(self) -> None:
        for suffix in ("DISABLE_AUTO_SYNC", "DISABLE_VERIFY_SLOT"):
            for spelling, expected in (("true", "1"), ("yes", "1"), ("on", "1"), ("false", "0"), ("no", "0"), ("off", "0")):
                with self.subTest(suffix=suffix, spelling=spelling):
                    native = {"PITLOOP_" + suffix: spelling}
                    env = dict(native)
                    config.apply_setting_compat(env)
                    self.assertEqual(env["OCX_" + suffix], expected)
                    self.assertEqual(config.worker_setting_env(native)["OCX_" + suffix], expected)
                    legacy = {"OCX_" + suffix: spelling}
                    self.stderr_of(config.apply_setting_compat, legacy)
                    self.assertEqual(legacy["OCX_" + suffix], expected)
                    self.assertEqual(self.stderr_of(config.worker_setting_env, {"OCX_" + suffix: spelling})[0]["OCX_" + suffix], expected)
                    pair = {"PITLOOP_" + suffix: "1" if expected == "1" else "0", "OCX_" + suffix: spelling}
                    self.stderr_of(config.apply_setting_compat, pair)
                    self.assertEqual(pair["OCX_" + suffix], expected)

    def test_the_verify_slot_reader_agrees_after_compat(self) -> None:
        for native, expected in (("true", True), ("on", True), ("false", False), ("0", False)):
            with self.subTest(native=native):
                env = {"PITLOOP_DISABLE_VERIFY_SLOT": native}
                config.apply_setting_compat(env)
                with mock.patch.dict(os.environ, env, clear=True):
                    self.assertIs(verify_slot.verify_slot_disabled(), expected)

    def test_unrecognised_toggle_values_are_left_alone_and_never_invented(self) -> None:
        env = {"PITLOOP_DISABLE_AUTO_SYNC": "maybe"}
        config.apply_setting_compat(env)
        self.assertEqual(env["OCX_DISABLE_AUTO_SYNC"], "maybe")
        env = {"OCX_DISABLE_AUTO_SYNC": "maybe"}
        self.stderr_of(config.apply_setting_compat, env)
        self.assertEqual(env["OCX_DISABLE_AUTO_SYNC"], "maybe")
        env = {}
        config.apply_setting_compat(env)
        self.assertEqual(env, {})

    def test_conflicting_toggle_pairs_still_refuse_before_any_rewrite(self) -> None:
        for native, legacy in (("1", "false"), ("true", "0"), ("no", "on")):
            with self.subTest(native=native, legacy=legacy):
                env = {"PITLOOP_DISABLE_HERDR_LABEL_LOOKUP": native, "OCX_DISABLE_HERDR_LABEL_LOOKUP": legacy}
                snapshot = dict(env)
                with self.assertRaises(config.SettingConflictError):
                    config.apply_setting_compat(env)
                with self.assertRaises(config.SettingConflictError):
                    config.worker_setting_env(env)
                self.assertEqual(env, snapshot)

    def test_restore_gives_back_the_callers_original_legacy_spelling(self) -> None:
        env = {"OCX_DISABLE_AUTO_SYNC": "true", "PITLOOP_DISABLE_VERIFY_SLOT": "yes"}
        undo = self.stderr_of(config.apply_setting_compat, env)[0]
        self.assertEqual((env["OCX_DISABLE_AUTO_SYNC"], env["OCX_DISABLE_VERIFY_SLOT"]), ("1", "1"))
        config.restore_setting_compat(undo, env)
        self.assertEqual(env, {"OCX_DISABLE_AUTO_SYNC": "true", "PITLOOP_DISABLE_VERIFY_SLOT": "yes"})

    def test_compat_is_idempotent_and_emits_no_second_warning(self) -> None:
        env = {"PITLOOP_DISABLE_AUTO_SYNC": "true", "OCX_DISABLE_AUTO_SYNC": "on"}
        self.stderr_of(config.apply_setting_compat, env)
        first = dict(env)
        again, err = self.stderr_of(config.apply_setting_compat, env)
        self.assertEqual(env, first)
        self.assertEqual(err, "")

    def test_main_runs_the_legacy_consumer_with_the_canonical_value_and_then_restores(self) -> None:
        seen: dict[str, str | None] = {}

        def probe(_arguments) -> int:
            seen["value"] = os.environ.get("OCX_DISABLE_HERDR_LABEL_LOOKUP")
            return 0

        os.environ.update({"PITLOOP_DISABLE_HERDR_LABEL_LOOKUP": "yes", "HOME": str(self.root)})
        with mock.patch.object(cli, "_main_after_compat", side_effect=lambda *a: probe(None)):
            self.assertEqual(cli.main(["status"]), 0)
        self.assertEqual(seen["value"], "1")
        self.assertNotIn("OCX_DISABLE_HERDR_LABEL_LOOKUP", os.environ)


class WorkerEnvTests(IsolatedCase):
    def test_worker_gets_both_names_with_one_value(self) -> None:
        env = config.worker_setting_env({
            "OCX_ROLE": "executor", "OCX_TASK_ID": "t1", "PITLOOP_PLANNER_PANE": PLANNER_PANE,
            "OCX_DISABLE_PLANNER_NOTIFY": "1", "PITLOOP_DISABLE_PLANNER_NOTIFY": "0", "UNRELATED": "keep"})
        for suffix, value in (("ROLE", "executor"), ("TASK_ID", "t1"), ("PLANNER_PANE", PLANNER_PANE),
                              ("DISABLE_PLANNER_NOTIFY", "1")):
            self.assertEqual((env["PITLOOP_" + suffix], env["OCX_" + suffix]), (value, value))
        self.assertEqual(env["UNRELATED"], "keep")
        self.assertNotIn("OCX_DB_PATH", env)
        # The worker does not warn about names Pitloop filled in itself.
        _, err = self.stderr_of(config.resolve_setting, "ROLE", env)
        self.assertEqual(err, "")

    def test_worker_env_refuses_a_conflicting_pair(self) -> None:
        with self.assertRaises(config.SettingConflictError):
            config.worker_setting_env({"PITLOOP_PLANNER_PANE": "a", "OCX_PLANNER_PANE": "b"})
        with self.assertRaises(BackendError) as caught:
            _checked_setting_env({"PITLOOP_DB_PATH": SECRET_A, "OCX_DB_PATH": SECRET_B})
        self.assertNotIn(SECRET_A, str(caught.exception))
        self.assertIs(_checked_setting_env({"OCX_DB_PATH": SECRET_A})["OCX_DB_PATH"], SECRET_A)


class CliTests(IsolatedCase):
    def base(self) -> dict[str, str]:
        return {
            "HOME": str(self.root), "PITLOOP_CONFIG_PATH": str(self.root / "config.json"),
            "PITLOOP_MODELS_PATH": str(self.root / "models.toml"),
            "PITLOOP_ACTIVE_OVERRIDE_PATH": str(self.root / "override.json"),
        }

    def test_conflicting_db_path_refuses_before_any_file_is_written(self) -> None:
        env = {**self.base(), "PITLOOP_DB_PATH": str(self.root / "a.db"), "OCX_DB_PATH": str(self.root / "b.db"),
               "PITLOOP_STATE_PATH": str(self.root / "state.json")}
        with mock.patch.dict(os.environ, env):
            code, out, err = self.run_cli(["status", "--json"])
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("PITLOOP_DB_PATH", err)
        self.assertIn("OCX_DB_PATH", err)
        self.assertNotIn(str(self.root / "a.db"), err)
        self.assertEqual([p.name for p in self.root.iterdir()], [])

    def test_conflicting_policy_and_identity_refuse(self) -> None:
        for extra in ({"PITLOOP_SHUNT_MIN_LINES": "5", "OCX_SHUNT_MIN_LINES": "9"},
                      {"PITLOOP_PROJECT": "a", "OCX_PROJECT": "b"},
                      {"PITLOOP_CONFIG_PATH": str(self.root / "c1.json"), "OCX_CONFIG_PATH": str(self.root / "c2.json")}):
            with self.subTest(extra=extra), mock.patch.dict(os.environ, {**self.base(), **extra}):
                code, out, err = self.run_cli(["status", "--json"])
                self.assertEqual((code, out), (2, ""))
                self.assertIn("refusing", err)

    def test_conflicting_toggle_refuses_even_when_spelled_differently(self) -> None:
        env = {**self.base(), "PITLOOP_DISABLE_AUTO_SYNC": "true", "OCX_DISABLE_AUTO_SYNC": "off"}
        with mock.patch.dict(os.environ, env):
            code, out, err = self.run_cli(["status", "--json"])
        self.assertEqual((code, out), (2, ""))
        self.assertIn("PITLOOP_DISABLE_AUTO_SYNC", err)
        self.assertIn("OCX_DISABLE_AUTO_SYNC", err)

    def test_conflicting_settings_never_block_a_hook(self) -> None:
        env = {**self.base(), "PITLOOP_PLANNER_PANE": "a", "OCX_PLANNER_PANE": "b"}
        with mock.patch.dict(os.environ, env), mock.patch("sys.argv", ["pitloop", "hook"]):
            code, out, err = self.run_cli(["hook"])
        self.assertEqual((code, out), (0, ""))
        self.assertIn("PLANNER_PANE", err)

    def test_legacy_name_warns_on_stderr_only_and_keeps_json_clean(self) -> None:
        env = {**self.base(), "OCX_DB_PATH": str(self.root / "ocx.db"), "PITLOOP_STATE_PATH": str(self.root / "s.json")}
        with mock.patch.dict(os.environ, env):
            code, out, err = self.run_cli(["status", "--json"])
        self.assertEqual(code, 0, err)
        json.loads(out)  # stdout is still one clean JSON document
        self.assertNotIn("deprecated", out)
        self.assertIn("OCX_DB_PATH is deprecated", err)
        self.assertNotIn(str(self.root), err)

    def test_new_names_only_run_silently(self) -> None:
        env = {**self.base(), "PITLOOP_DB_PATH": str(self.root / "ocx.db"), "PITLOOP_STATE_PATH": str(self.root / "s.json")}
        with mock.patch.dict(os.environ, env):
            code, out, err = self.run_cli(["status", "--json"])
        self.assertEqual(code, 0, err)
        json.loads(out)
        self.assertNotIn("deprecated", err)
        self.assertTrue((self.root / "ocx.db").exists())


class AdapterLaunchTests(IsolatedCase):
    """Adapter to launch plan to worker environment."""

    CONTRACT = TaskContract(project="proj", task_id="child", repo_root="/r", goal="g", tier=2)

    def inherited(self, **extra: str) -> dict[str, str]:
        return {"PITLOOP_TASK_ID": "parent", "PITLOOP_ROLE": "executor", "PITLOOP_ATTEMPT_ID": "9",
                "PITLOOP_PROJECT": "other", "PITLOOP_TIER": "3", "HOME": "/h", **extra}

    def test_inherited_pitloop_markers_never_conflict_with_the_child_values(self) -> None:
        db, state = self.root / "child.db", self.root / "child-state.json"
        base = self.inherited(PITLOOP_DB_PATH=str(self.root / "parent.db"),
                              PITLOOP_STATE_PATH=str(self.root / "parent-state.json"))
        plan = ClaudeAdapter().build_launch_plan(
            self.CONTRACT, prompt_text="", base_env=base, db_path=db, state_path=state, attempt_id=2)
        env = config.worker_setting_env(plan.env)
        config.check_settings(env)  # no SettingConflictError
        for suffix, value in (("TASK_ID", "child"), ("ROLE", "executor"), ("PROJECT", "proj"),
                              ("ATTEMPT_ID", "2"), ("TIER", "2"), ("DB_PATH", str(db)), ("STATE_PATH", str(state))):
            self.assertEqual((env["PITLOOP_" + suffix], env["OCX_" + suffix]), (value, value), suffix)

    def test_build_worker_env_refuses_a_conflicting_source_before_filtering(self) -> None:
        for suffix, pair in (("DB_PATH", (SECRET_A, SECRET_B)), ("PLANNER_PANE", ("w1:p1", "w9:p9"))):
            with self.subTest(suffix=suffix):
                base = {"PITLOOP_" + suffix: pair[0], "OCX_" + suffix: pair[1]}
                with self.assertRaises(config.SettingConflictError) as caught:
                    build_worker_env(self.CONTRACT, base_env=base)
                for secret in pair:
                    self.assertNotIn(secret, str(caught.exception))
                with self.assertRaises(config.SettingConflictError):
                    ClaudeAdapter().build_launch_plan(self.CONTRACT, prompt_text="", base_env=base)

    def test_notify_suppression_survives_the_launch_even_when_scrubbed(self) -> None:
        for extra in ({"PITLOOP_DISABLE_PLANNER_NOTIFY": "0", "OCX_DISABLE_PLANNER_NOTIFY": "1"},
                      {"PITLOOP_DISABLE_PLANNER_NOTIFY": "1"}, {"OCX_DISABLE_PLANNER_NOTIFY": "true"}):
            for scrub in (False, True):
                with self.subTest(extra=extra, scrub=scrub):
                    env = build_worker_env(self.CONTRACT, base_env={"HOME": "/h", **extra}, scrub=scrub)
                    self.assertEqual((env["PITLOOP_DISABLE_PLANNER_NOTIFY"], env["OCX_DISABLE_PLANNER_NOTIFY"]), ("1", "1"))
                    child = config.worker_setting_env(env)
                    self.assertTrue(config.setting_disabled("DISABLE_PLANNER_NOTIFY", child))

    def test_a_scrubbed_launch_injects_nothing_when_notifications_are_enabled(self) -> None:
        env = build_worker_env(self.CONTRACT, base_env={"HOME": "/h", "OCX_DISABLE_PLANNER_NOTIFY": "0"}, scrub=True)
        self.assertNotIn("PITLOOP_DISABLE_PLANNER_NOTIFY", env)
        self.assertNotIn("OCX_DISABLE_PLANNER_NOTIFY", env)

    def test_worker_env_carries_canonical_toggles_for_legacy_readers(self) -> None:
        for suffix in TOGGLES:
            for family, spelling, expected in (("PITLOOP_", "true", "1"), ("OCX_", "yes", "1"),
                                               ("PITLOOP_", "off", "0"), ("OCX_", "false", "0")):
                with self.subTest(suffix=suffix, family=family, spelling=spelling):
                    env = build_worker_env(self.CONTRACT, base_env={"HOME": "/h", family + suffix: spelling})
                    self.assertEqual(env["OCX_" + suffix], expected)
                    self.assertEqual(env["PITLOOP_" + suffix], expected)
                    config.check_settings(env)

    def test_mixed_equal_toggle_pair_in_the_launch_source_is_canonical(self) -> None:
        env = build_worker_env(self.CONTRACT, base_env={
            "HOME": "/h", "PITLOOP_DISABLE_HERDR_LABEL_LOOKUP": "1", "OCX_DISABLE_HERDR_LABEL_LOOKUP": "true"})
        self.assertEqual((env["PITLOOP_DISABLE_HERDR_LABEL_LOOKUP"], env["OCX_DISABLE_HERDR_LABEL_LOOKUP"]), ("1", "1"))
        runner = mock.Mock()
        env = {**env, "HERDR_PANE_ID": "w3:p1", "PATH": "/x"}
        with mock.patch("shutil.which", return_value="/x/herdr"), mock.patch("subprocess.run", runner):
            self.assertEqual(universal_hook._herdr_pane_label(env), "")
        runner.assert_not_called()


class PoolLaunchTests(IsolatedCase):
    """The pool shell receives the resolved globals; a conflict touches no pane."""

    SLOT = {"session": "pool-session", "pane_id": "w2:p1", "tab_label": "6-executor-sessions"}

    def backend(self):
        self.runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        return ExecutorPoolBackend(
            tab_substr="executor", runner=self.runner,
            ocx_argv_builder=lambda pane: ["pitloop", "run", "task-1", "--executor", "claude"])

    def launch(self, plan_env=None):
        plan = SimpleNamespace(executor="claude", model="m", herdr_kind="claude", env=dict(plan_env or {}))
        with mock.patch("ocx.herdr.find_free_executor_pool_pane", return_value=(self.SLOT, 1)):
            return self.backend().launch(plan, task_id="task-1")

    def pane_command(self) -> str:
        return self.runner.call_args_list[0][0][0][6]

    def test_suppression_and_storage_paths_reach_the_pool_shell_under_both_names(self) -> None:
        db = self.root / "pool.db"
        os.environ.update({"PITLOOP_DISABLE_PLANNER_NOTIFY": "0", "OCX_DISABLE_PLANNER_NOTIFY": "1",
                           "PITLOOP_DB_PATH": str(db), "PITLOOP_STATE_PATH": "rel/state.json",
                           "PITLOOP_DISABLE_AUTO_SYNC": "1"})
        self.stderr_of(self.launch)
        command = self.pane_command()
        for prefix in ("PITLOOP_", "OCX_"):
            self.assertIn(prefix + "DISABLE_PLANNER_NOTIFY=1", command)
            self.assertIn(prefix + "DB_PATH=" + str(db), command)
            self.assertIn(prefix + "STATE_PATH=" + os.path.abspath("rel/state.json"), command)
            self.assertIn(prefix + "DISABLE_AUTO_SYNC=1", command)

    def test_pool_toggles_are_canonical_under_both_names(self) -> None:
        os.environ.update({"PITLOOP_DISABLE_AUTO_SYNC": "true", "OCX_DISABLE_VERIFY_SLOT": "off",
                           "PITLOOP_DISABLE_HERDR_LABEL_LOOKUP": "1", "OCX_DISABLE_HERDR_LABEL_LOOKUP": "yes"})
        self.stderr_of(self.launch)
        tokens = shlex.split(self.pane_command())
        for prefix in ("PITLOOP_", "OCX_"):
            self.assertIn(prefix + "DISABLE_AUTO_SYNC=1", tokens)
            self.assertIn(prefix + "DISABLE_VERIFY_SLOT=0", tokens)
            self.assertIn(prefix + "DISABLE_HERDR_LABEL_LOOKUP=1", tokens)

    def test_nothing_is_forwarded_when_no_global_setting_is_set(self) -> None:
        self.launch()
        command = self.pane_command()
        for suffix in config.SETTINGS:
            if suffix in ("PLANNER_PANE", "PLANNER_SESSION"):
                continue
            self.assertNotIn("PITLOOP_" + suffix + "=", command)
            self.assertNotIn("OCX_" + suffix + "=", command)

    def test_a_conflict_refuses_before_any_pane_lookup_reclaim_or_split(self) -> None:
        os.environ.update({"PITLOOP_STATE_PATH": SECRET_A, "OCX_STATE_PATH": SECRET_B})
        backend = self.backend()
        plan = SimpleNamespace(executor="claude", model="m", herdr_kind="claude", env={})
        with mock.patch("ocx.herdr.find_free_executor_pool_pane") as find, \
                mock.patch("ocx.herdr.split_executor_pool_pane") as split, \
                mock.patch("ocx.herdr.inspect_executor_pool") as inspect, \
                mock.patch.object(ExecutorPoolBackend, "reclaim_idle_slots") as reclaim:
            with self.assertRaises(BackendError) as caught:
                backend.launch(plan, task_id="task-1")
        for fake in (find, split, inspect, reclaim, self.runner):
            fake.assert_not_called()
        self.assertIn("PITLOOP_STATE_PATH", str(caught.exception))
        for secret in (SECRET_A, SECRET_B):
            self.assertNotIn(secret, str(caught.exception))

    def test_a_conflict_between_plan_and_process_refuses_too(self) -> None:
        os.environ["OCX_PLANNER_PANE"] = "w1:p1"
        backend = self.backend()
        plan = SimpleNamespace(executor="claude", model="m", herdr_kind="claude", env={"PITLOOP_PLANNER_PANE": "w9:p9"})
        with mock.patch("ocx.herdr.find_free_executor_pool_pane") as find:
            with self.assertRaises(BackendError):
                backend.launch(plan, task_id="task-1")
        find.assert_not_called()
        self.runner.assert_not_called()


class LegacyWarningTests(IsolatedCase):
    """A caller-supplied legacy name warns once, on stderr only."""

    def paths(self, **extra: str) -> dict[str, str]:
        return {"HOME": str(self.root), "PITLOOP_CONFIG_PATH": str(self.root / "config.json"),
                "PITLOOP_MODELS_PATH": str(self.root / "models.toml"),
                "PITLOOP_DB_PATH": str(self.root / "ocx.db"), "PITLOOP_STATE_PATH": str(self.root / "s.json"),
                **extra}

    def test_legacy_only_active_override_path_warns_and_keeps_json_clean(self) -> None:
        env = self.paths(OCX_ACTIVE_OVERRIDE_PATH=str(self.root / "override.json"))
        with mock.patch.dict(os.environ, env):
            code, out, err = self.run_cli(["use", "--status", "--json"])
        self.assertEqual(code, 0, err)
        json.loads(out)
        self.assertEqual(err.count("OCX_ACTIVE_OVERRIDE_PATH is deprecated"), 1)
        self.assertIn("PITLOOP_ACTIVE_OVERRIDE_PATH", err)
        self.assertNotIn(str(self.root / "override.json"), err)

    def test_legacy_only_disable_toggles_warn_once_without_their_value(self) -> None:
        for name in ("OCX_DISABLE_AUTO_SYNC", "OCX_DISABLE_PLANNER_NOTIFY"):
            with self.subTest(name=name):
                config.reset_legacy_setting_warnings()
                with mock.patch.dict(os.environ, self.paths(**{name: "1"})):
                    code, out, err = self.run_cli(["status", "--json"])
                self.assertEqual(code, 0, err)
                json.loads(out)
                self.assertEqual(err.count(name + " is deprecated"), 1)
                self.assertIn(name.replace("OCX_", "PITLOOP_"), err)

    def test_setting_disabled_warns_unless_asked_not_to(self) -> None:
        env = {"OCX_DISABLE_VERIFY_SLOT": "1"}
        disabled, err = self.stderr_of(config.setting_disabled, "DISABLE_VERIFY_SLOT", env, warn=False)
        self.assertEqual((disabled, err), (True, ""))
        disabled, err = self.stderr_of(config.setting_disabled, "DISABLE_VERIFY_SLOT", env)
        self.assertTrue(disabled)
        self.assertEqual(err.count("OCX_DISABLE_VERIFY_SLOT is deprecated"), 1)
        self.assertEqual(self.stderr_of(config.setting_disabled, "DISABLE_VERIFY_SLOT", env)[1], "")

    def test_apply_setting_compat_warns_after_the_check_and_before_mirroring(self) -> None:
        env = {"OCX_LOGS_DIR": str(self.root / "logs"), "PITLOOP_SHUNT_MIN_LINES": "5"}
        _, err = self.stderr_of(config.apply_setting_compat, env)
        self.assertEqual(err.count("OCX_LOGS_DIR is deprecated"), 1)
        self.assertNotIn("OCX_SHUNT_MIN_LINES", err)  # a name Pitloop filled in itself never warns
        self.assertEqual(env["OCX_SHUNT_MIN_LINES"], "5")

    def test_canonicalising_a_legacy_toggle_value_still_warns_once_and_never_shows_it(self) -> None:
        env = {"OCX_DISABLE_HERDR_LABEL_LOOKUP": "true"}
        _, err = self.stderr_of(config.apply_setting_compat, env)
        self.assertEqual(err.count("OCX_DISABLE_HERDR_LABEL_LOOKUP is deprecated"), 1)
        self.assertNotIn("true", err.replace("PITLOOP_DISABLE_HERDR_LABEL_LOOKUP", ""))


class MirrorMarkerTests(IsolatedCase):
    """The mirror marker silences warnings only; an unequal pair always refuses."""

    MIRRORED = {"PITLOOP_DB_PATH": SECRET_A, "PITLOOP_PLANNER_PANE": "w9:p1", "PITLOOP_ROLE": "executor"}

    def mirrored(self) -> dict[str, str]:
        env = config.worker_setting_env(dict(self.MIRRORED))
        self.assertIn("DB_PATH", env["PITLOOP_SETTINGS_MIRRORED"])
        return env

    def test_overriding_either_name_of_a_mirrored_pair_refuses_everywhere(self) -> None:
        for name, other in (("OCX_DB_PATH", SECRET_B), ("PITLOOP_DB_PATH", SECRET_B),
                            ("OCX_PLANNER_PANE", "w9:p9"), ("PITLOOP_PLANNER_PANE", "w9:p9"),
                            ("OCX_ROLE", "critic")):
            suffix = name.split("_", 1)[1]
            with self.subTest(name=name):
                child = {**self.mirrored(), name: other}
                for call in (lambda: config.resolve_setting(suffix, child), lambda: config.check_settings(child),
                             lambda: config.worker_setting_env(child),
                             lambda: config.apply_setting_compat(dict(child))):
                    with self.assertRaises(config.SettingConflictError) as caught:
                        call()
                    self.assertIn("PITLOOP_" + suffix, str(caught.exception))
                    self.assertIn("OCX_" + suffix, str(caught.exception))
                    for value in (SECRET_A, SECRET_B, "w9:p1", "w9:p9", "critic"):
                        self.assertNotIn(value, str(caught.exception))

    def test_a_mirrored_toggle_pair_that_disagrees_still_refuses(self) -> None:
        child = config.worker_setting_env({"PITLOOP_DISABLE_AUTO_SYNC": "true"})
        self.assertEqual(child["OCX_DISABLE_AUTO_SYNC"], "1")
        child["OCX_DISABLE_AUTO_SYNC"] = "0"
        with self.assertRaises(config.SettingConflictError):
            config.check_settings(child)

    def test_equal_mirrored_pairs_never_warn_again_and_stay_stable(self) -> None:
        env = self.mirrored()
        for suffix in ("DB_PATH", "PLANNER_PANE", "ROLE"):
            self.assertEqual(self.stderr_of(config.resolve_setting, suffix, env)[1], "")
        self.assertEqual(self.stderr_of(config.check_settings, env)[1], "")
        again, err = self.stderr_of(config.worker_setting_env, env)
        self.assertEqual((again, err), (env, ""))

    def test_main_leaves_no_mirrored_names_behind_for_the_next_invocation(self) -> None:
        os.environ["PITLOOP_DISABLE_AUTO_SYNC"] = "0"
        os.environ.update({"PITLOOP_DB_PATH": str(self.root / "ocx.db"), "PITLOOP_STATE_PATH": str(self.root / "s.json"),
                           "HOME": str(self.root), "PITLOOP_CONFIG_PATH": str(self.root / "c.json"),
                           "PITLOOP_MODELS_PATH": str(self.root / "m.toml")})
        self.run_cli(["status", "--json"])
        self.assertNotIn("OCX_DISABLE_AUTO_SYNC", os.environ)
        self.assertNotIn("PITLOOP_SETTINGS_MIRRORED", os.environ)
        os.environ["PITLOOP_DISABLE_AUTO_SYNC"] = "1"  # a changed value in the same process is not a conflict
        config.check_settings()


class LegacyNativeParityTests(IsolatedCase):
    """Legacy-only and native-only launches give the worker the same configuration."""

    CONTRACT = TaskContract(project="proj", task_id="child", repo_root="/r", goal="g", tier=2)

    def values(self) -> dict[str, str]:
        values = {}
        for suffix, kind in config.SETTINGS.items():
            if suffix in ("PLANNER_PANE", "PLANNER_SESSION", "ROLE", "PROJECT", "TASK_ID", "TIER", "ATTEMPT_ID"):
                continue
            values[suffix] = (
                str(self.root / suffix.lower()) if kind == "path" else f"{self.root}/a:{self.root}/b" if kind == "path_list"
                else "1" if kind in ("toggle", "notify_disable")
                else "7" if kind == "policy" else "alice")
        return values

    def launch_env(self, prefix: str, scrub: bool = False, **kwargs) -> dict[str, str]:
        base = {prefix + suffix: value for suffix, value in self.values().items()}
        return config.worker_setting_env(build_worker_env(self.CONTRACT, base_env={"HOME": "/h", **base}, scrub=scrub, **kwargs))

    def test_every_global_setting_reaches_the_worker_identically(self) -> None:
        legacy, native = self.launch_env("OCX_"), self.launch_env("PITLOOP_")
        for suffix, value in self.values().items():
            with self.subTest(suffix=suffix):
                for env in (legacy, native):
                    self.assertEqual(self.stderr_of(config.resolve_setting, suffix, env)[0], value)
                    self.assertEqual(env["PITLOOP_" + suffix], env["OCX_" + suffix])
        config.check_settings(legacy)
        self.assertEqual({k: v for k, v in legacy.items() if k.startswith(("OCX_", "PITLOOP_"))},
                         {k: v for k, v in native.items() if k.startswith(("OCX_", "PITLOOP_"))})

    def test_non_canonical_toggles_reach_both_families_identically(self) -> None:
        for spelling, expected in (("true", "1"), ("off", "0")):
            with self.subTest(spelling=spelling):
                def values():
                    return {s: spelling for s in TOGGLES}
                legacy = config.worker_setting_env(build_worker_env(
                    self.CONTRACT, base_env={"HOME": "/h", **{"OCX_" + k: v for k, v in values().items()}}))
                native = config.worker_setting_env(build_worker_env(
                    self.CONTRACT, base_env={"HOME": "/h", **{"PITLOOP_" + k: v for k, v in values().items()}}))
                for suffix in TOGGLES:
                    self.assertEqual(legacy["OCX_" + suffix], expected)
                    self.assertEqual(native["OCX_" + suffix], expected)
                    self.assertEqual(legacy["PITLOOP_" + suffix], native["PITLOOP_" + suffix])

    def test_explicit_db_and_state_paths_still_replace_the_inherited_ones(self) -> None:
        db, state = self.root / "child.db", self.root / "child-state.json"
        for prefix in ("OCX_", "PITLOOP_"):
            env = self.launch_env(prefix, db_path=db, state_path=state)
            self.assertEqual((env["PITLOOP_DB_PATH"], env["OCX_DB_PATH"]), (str(db), str(db)))
            self.assertEqual((env["PITLOOP_STATE_PATH"], env["OCX_STATE_PATH"]), (str(state), str(state)))

    def test_task_owned_settings_never_ride_along(self) -> None:
        base = {"OCX_TASK_ID": "parent", "OCX_ROLE": "critic", "PITLOOP_PROJECT": "other", "OCX_DISABLE_AUTO_SYNC": "1"}
        env = build_worker_env(self.CONTRACT, base_env=base)
        self.assertEqual((env["OCX_TASK_ID"], env["OCX_PROJECT"], env["OCX_ROLE"]), ("child", "proj", "executor"))
        self.assertNotIn("PITLOOP_TASK_ID", env)
        self.assertEqual(env["OCX_DISABLE_AUTO_SYNC"], env["PITLOOP_DISABLE_AUTO_SYNC"])

    def test_a_scrubbed_launch_is_identical_for_both_name_families(self) -> None:
        self.assertEqual(self.launch_env("OCX_", scrub=True), self.launch_env("PITLOOP_", scrub=True))

    def pool_settings(self, plan_env: dict[str, str]) -> dict[str, str]:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        backend = ExecutorPoolBackend(tab_substr="executor", runner=runner,
                                      ocx_argv_builder=lambda pane: ["pitloop", "run", "task-1"])
        plan = SimpleNamespace(executor="claude", model="m", herdr_kind="claude", env=dict(plan_env))
        slot = {"session": "pool-session", "pane_id": "w2:p1", "tab_label": "6-executor-sessions"}
        with mock.patch("ocx.herdr.find_free_executor_pool_pane", return_value=(slot, 1)):
            backend.launch(plan, task_id="task-1")
        tokens = shlex.split(runner.call_args_list[0][0][0][6])
        return {t.split("=", 1)[0]: t.split("=", 1)[1] for t in tokens if t.startswith(("OCX_", "PITLOOP_")) and "=" in t}

    def test_the_pool_pane_gets_the_same_settings_from_either_name_family(self) -> None:
        legacy_plan = build_worker_env(self.CONTRACT, base_env={"HOME": "/h", **{"OCX_" + k: v for k, v in self.values().items()}})
        native_plan = build_worker_env(self.CONTRACT, base_env={"HOME": "/h", **{"PITLOOP_" + k: v for k, v in self.values().items()}})
        legacy, native = self.pool_settings(legacy_plan), self.pool_settings(native_plan)
        self.assertEqual(legacy, native)
        for suffix in self.values():
            if suffix in ("MODELS_PATH", "ACTOR"):
                continue  # MODELS_PATH has its own shared-path rule; ACTOR is a process identity, not a path or policy
            self.assertEqual(legacy["PITLOOP_" + suffix], legacy["OCX_" + suffix], suffix)

    def test_process_level_legacy_settings_also_reach_the_pool_pane(self) -> None:
        os.environ.update({"OCX_" + k: v for k, v in self.values().items() if k not in ("MODELS_PATH",)})
        settings = self.stderr_of(self.pool_settings, {})[0]
        for suffix in ("DB_PATH", "STATE_PATH", "LOGS_DIR", "LOG_DIR", "CONFIG_PATH", "DIAGNOSTICS_PATH", "ACTIVE_OVERRIDE_PATH",
                       "DISABLE_AUTO_SYNC", "DISABLE_HERDR_LABEL_LOOKUP", "DISABLE_VERIFY_SLOT", "SHUNT_MIN_LINES"):
            self.assertIn("PITLOOP_" + suffix, settings)
            self.assertEqual(settings["PITLOOP_" + suffix], settings["OCX_" + suffix])


class HookCommandExitTests(IsolatedCase):
    """Every installed hook command exits 0 on a settings conflict; every other command exits 2."""

    def run_main(self, argv: list[str]) -> tuple[int, str, str, list[Path]]:
        os.environ.update({"HOME": str(self.root), "XDG_DATA_HOME": str(self.root / "data"),
                           "PITLOOP_DB_PATH": str(self.root / "a.db"), "OCX_DB_PATH": str(self.root / "b.db")})
        before = sorted(self.root.rglob("*"))
        code, out, err = self.run_cli(argv)
        after = sorted(self.root.rglob("*"))
        self.assertEqual(before, after, "zero filesystem writes")
        self.assertEqual(out, "")
        for name in ("PITLOOP_DB_PATH", "OCX_DB_PATH"):
            self.assertIn(name, err)
        self.assertNotIn(str(self.root), err)
        return code, out, err, after

    def test_hook_exits_zero(self) -> None:
        self.assertEqual(self.run_main(["hook"])[0], 0)

    def test_hook_event_exits_zero(self) -> None:
        self.assertEqual(self.run_main(["hook-event"])[0], 0)

    def test_codex_notify_exits_zero(self) -> None:
        self.assertEqual(self.run_main(["codex-notify", "{}"])[0], 0)

    def test_global_options_before_the_subcommand_do_not_hide_it(self) -> None:
        for argv in (["--db", str(self.root / "x.db"), "hook-event"],
                     ["--logs-dir", str(self.root / "l"), "--state-out", str(self.root / "s.json"), "codex-notify", "{}"],
                     ["-P", "work", "hook", "stop"], ["--profile=work", "hook-event"],
                     ["--workspace-profile", "work", "--db=" + str(self.root / "x.db"), "hook"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_main(argv)[0], 0)

    def test_other_commands_still_exit_two_even_when_an_option_value_is_named_like_a_hook(self) -> None:
        for argv in (["status"], ["status", "--json"], ["--db", "hook", "status"], ["--logs-dir", "hook-event", "sync"],
                     ["-P", "codex-notify", "status"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.run_main(argv)[0], 2)


class ConflictWritesNothingTests(IsolatedCase):
    """A settings conflict prints to stderr and writes nothing, not even a diagnostic."""

    def test_no_mkdir_open_write_or_diagnostic_for_a_conflicting_command(self) -> None:
        diagnostics = self.root / "no" / "such" / "dir" / "diagnostics.jsonl"
        os.environ.update({"PITLOOP_DIAGNOSTICS_PATH": str(diagnostics), "HOME": str(self.root),
                           "PITLOOP_PLANNER_PANE": PLANNER_PANE, "OCX_PLANNER_PANE": "w9:p9"})
        for argv, expected in ((["hook"], 0), (["hook-event"], 0), (["codex-notify", "{}"], 0), (["status"], 2)):
            with self.subTest(argv=argv), mock.patch.object(Path, "mkdir") as mkdir, \
                    mock.patch.object(Path, "open") as opened, mock.patch.object(Path, "write_text") as written, \
                    mock.patch("os.makedirs") as makedirs, mock.patch("sqlite3.connect") as connect, \
                    mock.patch("ocx.schema.record_diagnostic") as record:
                code, out, err = self.run_cli(argv)
                for call in (mkdir, opened, written, makedirs, connect, record):
                    call.assert_not_called()
                self.assertEqual((code, out), (expected, ""))
                self.assertIn("PITLOOP_PLANNER_PANE", err)
                self.assertIn("OCX_PLANNER_PANE", err)
                self.assertNotIn(PLANNER_PANE, err)
        self.assertFalse((self.root / "no").exists())

    def test_the_default_diagnostics_path_is_not_written_either(self) -> None:
        os.environ.update({"HOME": str(self.root), "XDG_DATA_HOME": str(self.root / "data"),
                           "PITLOOP_PLANNER_PANE": PLANNER_PANE, "OCX_PLANNER_PANE": "w9:p9"})
        before = sorted(self.root.rglob("*"))
        with mock.patch.dict("sys.modules"):
            __import__("sys").modules.pop("unittest", None)  # record_diagnostic is otherwise skipped under a test run
            code, _, err = self.run_cli(["hook"])
        self.assertEqual(code, 0)
        self.assertEqual(sorted(self.root.rglob("*")), before)
        self.assertIn("OCX_PLANNER_PANE", err)


NEW_SETTINGS = {  # R2: every other OCX_* reader in src/ (kind, sample value)
    "CLAUDE_PROJECTS_DIR": ("path", "/zz/claude-projects"),
    "CODEX_SESSIONS_DIR": ("path", "/zz/codex-sessions"),
    "CODEX_SESSIONS_DIRS": ("path_list", "/zz/codex-a:/zz/codex-b"),
    "GEMINI_DIRS": ("path_list", "/zz/gemini-a:/zz/gemini-b"),
    "POOL_TAB": ("policy", "zz-pool-tab"),
    "ROLLOVER_STATE_DIR": ("path", "/zz/rollover"),
    "PORT_OFFSET": ("policy", "37"),
}
OTHER_VALUE = {"path": "/zz/other", "path_list": "/zz/other-a:/zz/other-b", "policy": "99"}
LIST_SETTINGS = ("CODEX_SESSIONS_DIRS", "GEMINI_DIRS")


class NewSettingsRegistrationTests(IsolatedCase):
    """R2 Blocker 1: the seven remaining OCX_* readers in src/ are registered, by name."""

    def test_each_name_is_registered_with_its_kind(self) -> None:
        for suffix, (kind, _) in NEW_SETTINGS.items():
            with self.subTest(suffix=suffix):
                self.assertEqual(config.SETTINGS.get(suffix), kind)

    def test_the_legacy_names_comment_block_lists_each_name(self) -> None:
        source = (Path(config.__file__)).read_text(encoding="utf-8")
        for suffix in NEW_SETTINGS:
            with self.subTest(suffix=suffix):
                self.assertIn("OCX_" + suffix, source)

    def test_five_states_for_each_new_name(self) -> None:
        for suffix, (kind, value) in NEW_SETTINGS.items():
            other = OTHER_VALUE[kind]
            with self.subTest(suffix=suffix):
                config.reset_legacy_setting_warnings()
                self.assertEqual(self.stderr_of(config.resolve_setting, suffix, {"PITLOOP_" + suffix: value}), (value, ""))
                got, err = self.stderr_of(config.resolve_setting, suffix, {"OCX_" + suffix: value})
                self.assertEqual(got, value)
                self.assertEqual(err.count("OCX_" + suffix), 1)
                self.assertNotIn(value, err)
                self.assertEqual(self.stderr_of(config.resolve_setting, suffix, {"PITLOOP_" + suffix: value, "OCX_" + suffix: value})[0], value)
                self.assertIsNone(config.resolve_setting(suffix, {}))
                with self.assertRaises(config.SettingConflictError) as caught:
                    config.resolve_setting(suffix, {"PITLOOP_" + suffix: value, "OCX_" + suffix: other})
                self.assertNotIn(value, str(caught.exception))
                self.assertNotIn(other, str(caught.exception))
                self.assertIn("OCX_" + suffix, str(caught.exception))

    def test_every_new_name_reaches_both_launch_paths_under_both_names(self) -> None:
        contract = TaskContract(project="proj", task_id="child", repo_root="/r", goal="g", tier=2)
        for family in ("PITLOOP_", "OCX_"):
            source = {"HOME": "/h", **{family + s: v for s, (_, v) in NEW_SETTINGS.items()}}
            worker = config.worker_setting_env(build_worker_env(contract, base_env=source))
            for suffix, (_, value) in NEW_SETTINGS.items():
                with self.subTest(family=family, suffix=suffix):
                    self.assertEqual((worker["PITLOOP_" + suffix], worker["OCX_" + suffix]), (value, value))


class PathListTests(IsolatedCase):
    """R2 Blocker 1: an explicit empty list is a SET value, never unset, through every layer."""

    def test_resolve_keeps_an_explicit_empty_list(self) -> None:
        for suffix in LIST_SETTINGS:
            with self.subTest(suffix=suffix):
                config.reset_legacy_setting_warnings()
                self.assertEqual(self.stderr_of(config.resolve_setting, suffix, {"PITLOOP_" + suffix: ""}), ("", ""))
                self.assertEqual(self.stderr_of(config.resolve_setting, suffix, {"PITLOOP_" + suffix: "  "})[0], "")
                got, err = self.stderr_of(config.resolve_setting, suffix, {"OCX_" + suffix: ""})
                self.assertEqual(got, "")
                self.assertEqual(err.count("OCX_" + suffix), 1)
                self.assertEqual(self.stderr_of(config.resolve_setting, suffix, {"PITLOOP_" + suffix: "", "OCX_" + suffix: ""})[0], "")
                self.assertIsNone(config.resolve_setting(suffix, {}))

    def test_empty_versus_value_conflicts_and_equal_lists_normalise_per_path(self) -> None:
        for suffix in LIST_SETTINGS:
            with self.subTest(suffix=suffix):
                for env in ({"PITLOOP_" + suffix: "", "OCX_" + suffix: "/a"}, {"PITLOOP_" + suffix: "/a", "OCX_" + suffix: ""},
                            {"PITLOOP_" + suffix: "/a:/b", "OCX_" + suffix: "/b:/a"}):
                    with self.assertRaises(config.SettingConflictError):
                        config.resolve_setting(suffix, env)
                    with self.assertRaises(config.SettingConflictError):
                        config.check_settings(env)
                same = {"PITLOOP_" + suffix: "/a/../a:/b", "OCX_" + suffix: "/a:/b"}
                self.assertEqual(self.stderr_of(config.resolve_setting, suffix, same)[0], "/a/../a:/b")
                self.stderr_of(config.check_settings, same)

    def test_apply_setting_compat_mirrors_the_empty_list(self) -> None:
        for suffix in LIST_SETTINGS:
            with self.subTest(suffix=suffix):
                env = {"PITLOOP_" + suffix: ""}
                undo = config.apply_setting_compat(env)
                self.assertEqual(env["OCX_" + suffix], "")
                self.assertIn(suffix, env["PITLOOP_SETTINGS_MIRRORED"])
                self.assertEqual(self.stderr_of(config.resolve_setting, suffix, env), ("", ""))
                config.restore_setting_compat(undo, env)
                self.assertEqual(env, {"PITLOOP_" + suffix: ""})

    def test_worker_setting_env_mirrors_the_empty_list_under_both_names(self) -> None:
        for suffix in LIST_SETTINGS:
            for source in ({"PITLOOP_" + suffix: ""}, {"OCX_" + suffix: ""}):
                with self.subTest(suffix=suffix, source=source):
                    worker = self.stderr_of(config.worker_setting_env, source)[0]
                    self.assertEqual((worker["PITLOOP_" + suffix], worker["OCX_" + suffix]), ("", ""))
                    self.assertIn(suffix, worker["PITLOOP_SETTINGS_MIRRORED"])
                    self.assertEqual(self.stderr_of(config.resolve_setting, suffix, worker), ("", ""))
                    self.assertEqual(self.stderr_of(config.worker_setting_env, worker)[0], worker)

    def test_build_worker_env_preserves_the_empty_list(self) -> None:
        contract = TaskContract(project="proj", task_id="child", repo_root="/r", goal="g", tier=2)
        for family in ("PITLOOP_", "OCX_"):
            source = {"HOME": "/h", family + "GEMINI_DIRS": "", family + "CODEX_SESSIONS_DIRS": ""}
            env = self.stderr_of(build_worker_env, contract, base_env=source)[0]
            for suffix in LIST_SETTINGS:
                with self.subTest(family=family, suffix=suffix):
                    self.assertEqual((env["PITLOOP_" + suffix], env["OCX_" + suffix]), ("", ""))
                    self.assertEqual(self.stderr_of(config.resolve_setting, suffix, env), ("", ""))
            scrubbed = self.stderr_of(build_worker_env, contract, base_env=source, scrub=True)[0]
            self.assertNotIn("PITLOOP_GEMINI_DIRS", scrubbed)  # the scrub allowlist is unchanged

    def test_a_nonempty_list_survives_the_launch_too(self) -> None:
        contract = TaskContract(project="proj", task_id="child", repo_root="/r", goal="g", tier=2)
        env = build_worker_env(contract, base_env={"HOME": "/h", "PITLOOP_GEMINI_DIRS": "/a:/b"})
        self.assertEqual((env["PITLOOP_GEMINI_DIRS"], env["OCX_GEMINI_DIRS"]), ("/a:/b", "/a:/b"))

    def pool_tokens(self, plan_env, process_env=None) -> list[str]:
        os.environ.update(process_env or {})
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        backend = ExecutorPoolBackend(tab_substr="executor", runner=runner,
                                      ocx_argv_builder=lambda pane: ["pitloop", "run", "task-1"])
        plan = SimpleNamespace(executor="claude", model="m", herdr_kind="claude", env=dict(plan_env))
        slot = {"session": "pool-session", "pane_id": "w2:p1", "tab_label": "6-executor-sessions"}
        with mock.patch("ocx.herdr.find_free_executor_pool_pane", return_value=(slot, 1)):
            self.stderr_of(backend.launch, plan, task_id="task-1")
        return shlex.split(runner.call_args_list[0][0][0][6])

    def test_the_pool_shell_receives_the_empty_list_under_both_names(self) -> None:
        for suffix in LIST_SETTINGS:
            for plan_env, process_env in (({"PITLOOP_" + suffix: "", "OCX_" + suffix: ""}, None),
                                          ({}, {"PITLOOP_" + suffix: ""}), ({}, {"OCX_" + suffix: ""})):
                with self.subTest(suffix=suffix, plan=plan_env, process=process_env), mock.patch.dict(os.environ):
                    tokens = self.pool_tokens(plan_env, process_env)
                    self.assertIn("PITLOOP_" + suffix + "=", tokens)
                    self.assertIn("OCX_" + suffix + "=", tokens)

    def test_an_empty_plan_list_beats_a_nonempty_process_list(self) -> None:
        with mock.patch.dict(os.environ):
            tokens = self.pool_tokens({"PITLOOP_GEMINI_DIRS": "", "OCX_GEMINI_DIRS": ""}, {"PITLOOP_GEMINI_DIRS": "/proc/a"})
        self.assertIn("PITLOOP_GEMINI_DIRS=", tokens)
        self.assertIn("OCX_GEMINI_DIRS=", tokens)
        self.assertNotIn("PITLOOP_GEMINI_DIRS=/proc/a", tokens)

    def test_a_nonempty_pool_list_is_made_absolute_per_part(self) -> None:
        with mock.patch.dict(os.environ):
            tokens = self.pool_tokens({}, {"PITLOOP_GEMINI_DIRS": "rel/a:/abs/b"})
        self.assertIn("OCX_GEMINI_DIRS=" + os.path.abspath("rel/a") + ":/abs/b", tokens)

    def test_the_tmux_shell_keeps_the_empty_list(self) -> None:
        from ocx.backends import build_tmux_shell_command
        plan = SimpleNamespace(argv=("harness",), cwd="/w", env={"PITLOOP_GEMINI_DIRS": "", "OCX_GEMINI_DIRS": ""})
        for restricted in (False, True):
            with self.subTest(restricted=restricted):
                outer = shlex.split(build_tmux_shell_command(plan, restricted=restricted))  # sh -c <line>
                tokens = shlex.split(outer[2])
                self.assertIn("PITLOOP_GEMINI_DIRS=", tokens)
                self.assertIn("OCX_GEMINI_DIRS=", tokens)

    def test_the_herdr_flags_keep_the_empty_list(self) -> None:
        from ocx.backends import HerdrBackend
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "{}", ""))
        plan = SimpleNamespace(argv=("harness",), cwd="/w", herdr_args=(), herdr_kind="claude", executor="claude", model="m",
                               env={"PITLOOP_GEMINI_DIRS": "", "OCX_GEMINI_DIRS": ""})
        backend = HerdrBackend(runner=runner)
        with contextlib.suppress(Exception):
            backend.launch(plan, task_id="t")
        flags = [part for call in runner.call_args_list for part in call[0][0]]
        self.assertIn("PITLOOP_GEMINI_DIRS=", flags)
        self.assertIn("OCX_GEMINI_DIRS=", flags)


class TokenAndBudgetConsumerTests(IsolatedCase):
    """R2 Blocker 1: the real consumers read through the one resolver."""

    def setUp(self) -> None:
        super().setUp()
        os.environ["HOME"] = str(self.root)
        (self.root / ".codex" / "sessions").mkdir(parents=True)
        (self.root / ".gemini" / "tmp").mkdir(parents=True)

    def test_claude_projects_dir(self) -> None:
        from ocx import tokens
        self.assertEqual(tokens.default_claude_projects_dir(), self.root / ".claude" / "projects")
        with mock.patch.dict(os.environ, {"PITLOOP_CLAUDE_PROJECTS_DIR": str(self.root / "n")}):
            self.assertEqual(tokens.default_claude_projects_dir(), self.root / "n")
        with mock.patch.dict(os.environ, {"OCX_CLAUDE_PROJECTS_DIR": str(self.root / "o")}):
            self.assertEqual(self.stderr_of(tokens.default_claude_projects_dir), (self.root / "o", "pitloop: warning: OCX_CLAUDE_PROJECTS_DIR is deprecated; use PITLOOP_CLAUDE_PROJECTS_DIR\n"))
        same = {"PITLOOP_CLAUDE_PROJECTS_DIR": str(self.root / "s"), "OCX_CLAUDE_PROJECTS_DIR": str(self.root / "s")}
        with mock.patch.dict(os.environ, same):
            self.assertEqual(self.stderr_of(tokens.default_claude_projects_dir)[0], self.root / "s")
        clash = {"PITLOOP_CLAUDE_PROJECTS_DIR": str(self.root / "a"), "OCX_CLAUDE_PROJECTS_DIR": str(self.root / "b")}
        with mock.patch.dict(os.environ, clash), self.assertRaises(config.SettingConflictError):
            tokens.default_claude_projects_dir()

    def list_cases(self, suffix: str, func) -> None:
        default = func()  # unset: the existing standard roots
        self.assertTrue(default)
        for env, expected in (({"PITLOOP_" + suffix: "/a:/b"}, [Path("/a"), Path("/b")]),
                              ({"OCX_" + suffix: "/a::/b"}, [Path("/a"), Path("/b")]),
                              ({"PITLOOP_" + suffix: "/a/../a:/b", "OCX_" + suffix: "/a:/b"}, [Path("/a/../a"), Path("/b")]),
                              ({"PITLOOP_" + suffix: ""}, []), ({"OCX_" + suffix: ""}, []),
                              ({"PITLOOP_" + suffix: "", "OCX_" + suffix: ""}, [])):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                config.reset_legacy_setting_warnings()
                self.assertEqual(self.stderr_of(func)[0], expected)
        for env in ({"PITLOOP_" + suffix: "", "OCX_" + suffix: "/a"}, {"PITLOOP_" + suffix: "/a", "OCX_" + suffix: "/b"}):
            with self.subTest(conflict=env), mock.patch.dict(os.environ, env), self.assertRaises(config.SettingConflictError):
                func()

    def test_codex_sessions_dirs(self) -> None:
        from ocx import tokens
        self.list_cases("CODEX_SESSIONS_DIRS", tokens.default_codex_sessions_dirs)

    def test_gemini_dirs(self) -> None:
        from ocx import tokens
        self.list_cases("GEMINI_DIRS", tokens.default_gemini_dirs)

    def sync_kwargs(self, env: dict[str, str]) -> dict:
        from ocx import budgets
        with mock.patch.dict(os.environ, env), mock.patch("ocx.tokens.sync_token_logs") as sync:
            self.stderr_of(budgets.sync_budget_tokens, mock.Mock())
        return sync.call_args.kwargs if sync.call_args else {}

    def test_budget_sync_reads_all_three_directories_through_the_resolver(self) -> None:
        native = self.sync_kwargs({"PITLOOP_CLAUDE_PROJECTS_DIR": "/c", "PITLOOP_CODEX_SESSIONS_DIR": "/x", "PITLOOP_GEMINI_DIRS": "/g1:/g2"})
        self.assertEqual((native["claude_projects_dir"], native["codex_sessions_dirs"], native["gemini_dirs"]),
                         (Path("/c"), [Path("/x")], [Path("/g1"), Path("/g2")]))
        legacy = self.sync_kwargs({"OCX_CLAUDE_PROJECTS_DIR": "/c", "OCX_CODEX_SESSIONS_DIR": "/x", "OCX_GEMINI_DIRS": "/g1:/g2"})
        self.assertEqual(legacy, native)
        equal = self.sync_kwargs({"PITLOOP_CODEX_SESSIONS_DIR": "/x/../x", "OCX_CODEX_SESSIONS_DIR": "/x", "PITLOOP_GEMINI_DIRS": "/g", "OCX_GEMINI_DIRS": "/g"})
        self.assertEqual(equal["codex_sessions_dirs"], [Path("/x/../x")])

    def test_budget_sync_keeps_an_explicit_empty_gemini_list(self) -> None:
        for env in ({"PITLOOP_GEMINI_DIRS": ""}, {"OCX_GEMINI_DIRS": ""}, {"PITLOOP_GEMINI_DIRS": "", "OCX_GEMINI_DIRS": ""}):
            with self.subTest(env=env):
                kwargs = self.sync_kwargs(env)
                self.assertEqual(kwargs["gemini_dirs"], [])

    def test_budget_sync_refuses_conflicts(self) -> None:
        from ocx import budgets
        for suffix, a, b in (("CLAUDE_PROJECTS_DIR", "/a", "/b"), ("CODEX_SESSIONS_DIR", "/a", "/b"), ("GEMINI_DIRS", "", "/b")):
            with self.subTest(suffix=suffix), mock.patch.dict(os.environ, {"PITLOOP_" + suffix: a, "OCX_" + suffix: b}), \
                    mock.patch("ocx.tokens.sync_token_logs") as sync:
                with self.assertRaises(config.SettingConflictError):
                    budgets.sync_budget_tokens(mock.Mock())
                sync.assert_not_called()

    def test_the_consumers_have_no_private_environment_reading(self) -> None:
        for module in ("tokens", "budgets"):
            text = (Path(config.__file__).parent / (module + ".py")).read_text(encoding="utf-8")
            for suffix in NEW_SETTINGS:
                with self.subTest(module=module, suffix=suffix):
                    self.assertNotIn('environ.get("OCX_' + suffix + '")', text)
                    self.assertNotIn('environ.get("PITLOOP_' + suffix + '")', text)


class DelegateEnvTests(IsolatedCase):
    """R2 Blocker 2: a delegate worker keeps no parent task identity under either name."""

    CONTRACT = TaskContract(project="proj", task_id="parent-task", repo_root="/r", goal="g", tier=3)
    TASK_OWNED = ("TASK_ID", "PROJECT", "TIER", "ATTEMPT_ID", "PLANNER_PANE", "PLANNER_SESSION")

    def parent_worker_env(self) -> dict[str, str]:
        base = {"HOME": str(self.root), "PITLOOP_PLANNER_PANE": PLANNER_PANE, "PITLOOP_PLANNER_SESSION": "demo-session", "HERDR_PANE_ID": "w1:p7",
                "HERDR_SESSION": "demo-session", "PITLOOP_DB_PATH": str(self.root / "ocx.db"), "OCX_DISABLE_AUTO_SYNC": "true",
                "OCX_GEMINI_DIRS": "", "CLAUDE_PROJECT_DIR": "/parent"}
        plan = ClaudeAdapter().build_launch_plan(self.CONTRACT, prompt_text="", base_env=base, attempt_id=4)
        return config.worker_setting_env(plan.env)

    def test_the_parent_worker_env_carries_the_task_markers_under_both_names(self) -> None:
        parent = self.parent_worker_env()  # positive control
        for suffix in self.TASK_OWNED:
            self.assertEqual(parent["PITLOOP_" + suffix] if suffix != "TASK_ID" else parent["OCX_TASK_ID"], parent["OCX_" + suffix])

    def test_no_parent_task_marker_survives_under_either_name(self) -> None:
        from ocx.delegate_runner import build_delegate_env
        worker = self.stderr_of(build_delegate_env, self.parent_worker_env())[0]
        for suffix in self.TASK_OWNED:
            for prefix in ("PITLOOP_", "OCX_"):
                self.assertNotIn(prefix + suffix, worker, prefix + suffix)
        for name in ("HERDR_PANE_ID", "HERDR_SESSION", "CLAUDE_PROJECT_DIR"):
            self.assertNotIn(name, worker)
        self.assertEqual((worker["PITLOOP_ROLE"], worker["OCX_ROLE"]), ("delegate", "delegate"))
        self.assertEqual(worker["PITLOOP_WORKER_PURPOSE"], "delegate")
        self.assertEqual(self.stderr_of(config.check_settings, worker)[1], "", "no conflict and no stray warning")

    def test_global_settings_are_kept_consistently_and_the_empty_list_stays_empty(self) -> None:
        from ocx.delegate_runner import build_delegate_env
        worker = self.stderr_of(build_delegate_env, self.parent_worker_env())[0]
        self.assertEqual((worker["PITLOOP_DB_PATH"], worker["OCX_DB_PATH"]), (str(self.root / "ocx.db"),) * 2)
        self.assertEqual((worker["PITLOOP_DISABLE_AUTO_SYNC"], worker["OCX_DISABLE_AUTO_SYNC"]), ("1", "1"))
        self.assertEqual((worker["PITLOOP_GEMINI_DIRS"], worker["OCX_GEMINI_DIRS"]), ("", ""))

    def test_a_legacy_only_parent_is_handled_and_a_conflicting_parent_refuses(self) -> None:
        from ocx.delegate_runner import build_delegate_env
        worker = self.stderr_of(build_delegate_env, {"OCX_ROLE": "executor", "OCX_TASK_ID": "t", "OCX_DB_PATH": SECRET_A})[0]
        self.assertEqual((worker["PITLOOP_ROLE"], worker["OCX_ROLE"], worker["PITLOOP_DB_PATH"]), ("delegate", "delegate", SECRET_A))
        self.assertNotIn("OCX_TASK_ID", worker)
        with self.assertRaises(config.SettingConflictError):
            build_delegate_env({"PITLOOP_DB_PATH": SECRET_A, "OCX_DB_PATH": SECRET_B})

    def test_a_non_hook_command_and_an_installed_hook_run_cleanly_under_the_delegate_env(self) -> None:
        from ocx.delegate_runner import build_delegate_env
        delegate = self.stderr_of(build_delegate_env, self.parent_worker_env())[0]
        delegate.update({"PITLOOP_STATE_PATH": str(self.root / "s.json"), "PITLOOP_CONFIG_PATH": str(self.root / "c.json"),
                         "PITLOOP_MODELS_PATH": str(self.root / "m.toml"), "PITLOOP_DB_PATH": str(self.root / "ocx.db")})
        delegate.pop("OCX_DB_PATH", None); delegate.pop("OCX_STATE_PATH", None)
        delegate.pop("OCX_CONFIG_PATH", None); delegate.pop("OCX_MODELS_PATH", None)
        delegate.pop("PITLOOP_SETTINGS_MIRRORED", None)
        observed: dict[str, str | None] = {}
        with mock.patch.dict(os.environ, delegate, clear=True):
            code, out, err = self.run_cli(["status", "--json"])
            self.assertEqual(code, 0, err)
            json.loads(out)
            self.assertNotIn("refusing", err)
            with mock.patch("sys.stdin", io.StringIO("{}")):
                hook_code, _, hook_err = self.run_cli(["hook-event"])
            self.assertEqual(hook_code, 0)
            self.assertNotIn("refusing", hook_err)
            observed["role"] = os.environ.get("PITLOOP_ROLE")
        self.assertEqual(observed["role"], "delegate")


class SingleAdapterCheckTests(IsolatedCase):
    """R2 Blocker 3: HarnessAdapter.build_launch_plan checks settings once, before any subprocess."""

    CONTRACT = TaskContract(project="proj", task_id="child", repo_root="/r", goal="g", tier=2, worktree=None)

    def adapters(self):
        from ocx.adapters import AgyAdapter, CodexAdapter, CustomHarnessAdapter, GeminiAdapter
        from ocx.harnesses import HarnessSpec
        spec = HarnessSpec(name="acme", family="custom", executable="acme-cli", default_model="acme-1", herdr_kind="acme",
                           argv_template=("run", "{prompt}"), restricted_argv_template=("run", "--safe", "{prompt}"))
        return [ClaudeAdapter(), CodexAdapter(), AgyAdapter(), GeminiAdapter(), CustomHarnessAdapter(spec)]

    def test_every_built_in_adapter_refuses_with_zero_subprocess_calls(self) -> None:
        conflict = {"PITLOOP_DB_PATH": SECRET_A, "OCX_DB_PATH": SECRET_B}
        for adapter in self.adapters():
            for restricted in (True, False):
                with self.subTest(adapter=type(adapter).__name__, restricted=restricted), \
                        mock.patch("subprocess.run") as run, mock.patch("subprocess.Popen") as popen, \
                        mock.patch("subprocess.check_output") as check_output, mock.patch("subprocess.call") as call:
                    with self.assertRaises(config.SettingConflictError) as caught:
                        adapter.build_launch_plan(self.CONTRACT, prompt_text="p", base_env=conflict, restricted=restricted)
                    for fake in (run, popen, check_output, call):
                        fake.assert_not_called()
                    self.assertNotIn(SECRET_A, str(caught.exception))

    def test_a_conflict_in_the_process_environment_refuses_when_no_base_env_is_given(self) -> None:
        os.environ.update({"PITLOOP_STATE_PATH": SECRET_A, "OCX_STATE_PATH": SECRET_B})
        for adapter in self.adapters():
            with self.subTest(adapter=type(adapter).__name__), mock.patch("subprocess.run") as run:
                with self.assertRaises(config.SettingConflictError):
                    adapter.build_launch_plan(self.CONTRACT, prompt_text="p", restricted=True)
                run.assert_not_called()

    def test_the_check_lives_once_in_the_base_class(self) -> None:
        from ocx import adapters as adapters_module
        text = Path(adapters_module.__file__).read_text(encoding="utf-8")
        self.assertEqual(text.count("check_settings("), 2, "one in HarnessAdapter.build_launch_plan, one kept in build_worker_env")
        for adapter in self.adapters():
            self.assertNotIn("build_launch_plan", type(adapter).__dict__, type(adapter).__name__)
            self.assertIn("_build_launch_plan", type(adapter).__dict__, type(adapter).__name__)

    def test_a_clean_environment_still_builds_a_plan_for_each_adapter(self) -> None:
        for adapter in self.adapters():
            with self.subTest(adapter=type(adapter).__name__):
                plan = adapter.build_launch_plan(self.CONTRACT, prompt_text="p", base_env={"HOME": "/h"})
                self.assertTrue(plan.argv)


class VerifierPortOffsetTests(IsolatedCase):
    """R3: verifier.run_shell_check resolves PORT_OFFSET once; nested CLI calls never see a conflicting pair."""

    COMPUTED = 123
    SCRIPT = (
        "import contextlib, io, os, sys\n"
        "print('PORT_OFFSETS', os.environ.get('PITLOOP_PORT_OFFSET'), os.environ.get('OCX_PORT_OFFSET'),\n"
        "      os.environ.get('PITLOOP_SETTINGS_MIRRORED') or '-')\n"
        "from ocx.cli import main\n"
        "code = 0\n"
        "with contextlib.redirect_stdout(io.StringIO()):\n"
        "    try:\n"
        "        code = main(['--help'])\n"
        "    except SystemExit as stop:\n"
        "        code = stop.code or 0\n"
        "sys.exit(code)\n"
    )

    def run_nested(self, **env: str):
        from ocx import verifier
        script = self.root / "nested.py"
        script.write_text(self.SCRIPT, encoding="utf-8")
        src_dir = str(Path(config.__file__).resolve().parents[1])
        command = (
            f"PYTHONPATH={shlex.quote(src_dir)} "
            f"{shlex.quote(__import__('sys').executable)} {shlex.quote(str(script))}"
        )
        with mock.patch.dict(os.environ, {"HOME": str(self.root), **env}):
            return verifier.run_shell_check("nested", command, self.root, port_offset=self.COMPUTED, timeout_sec=60)

    @staticmethod
    def offsets(result) -> tuple[str, str, str]:
        line = next(row for row in result.output_excerpt.splitlines() if row.startswith("PORT_OFFSETS"))
        return tuple(line.split()[1:4])  # type: ignore[return-value]

    def test_a_legacy_only_offset_is_kept_on_both_names_and_the_nested_cli_starts(self) -> None:
        result = self.run_nested(OCX_PORT_OFFSET="900")
        self.assertEqual(result.exit_code, 0, result.output_excerpt)
        self.assertEqual(self.offsets(result)[:2], ("900", "900"))
        self.assertNotIn("refusing", result.output_excerpt)
        # The caller supplied the legacy name, so the nested CLI still warns about it (once, no value).
        self.assertEqual(result.output_excerpt.count("OCX_PORT_OFFSET is deprecated"), 1)
        self.assertNotIn("900; use", result.output_excerpt)

    def test_a_pitloop_only_offset_is_kept_on_both_names_without_a_warning(self) -> None:
        result = self.run_nested(PITLOOP_PORT_OFFSET="5500")
        self.assertEqual(result.exit_code, 0, result.output_excerpt)
        self.assertEqual(self.offsets(result)[:2], ("5500", "5500"))
        self.assertNotIn("deprecated", result.output_excerpt)
        self.assertIn("PORT_OFFSET", self.offsets(result)[2])

    def test_neither_name_set_uses_the_computed_offset_without_a_warning(self) -> None:
        result = self.run_nested()
        self.assertEqual(result.exit_code, 0, result.output_excerpt)
        self.assertEqual(self.offsets(result)[:2], (str(self.COMPUTED), str(self.COMPUTED)))
        self.assertNotIn("deprecated", result.output_excerpt)
        self.assertIn("PORT_OFFSET", self.offsets(result)[2])

    def test_equal_caller_names_are_kept_and_the_caller_marker_is_not_widened(self) -> None:
        result = self.run_nested(PITLOOP_PORT_OFFSET="7000", OCX_PORT_OFFSET="7000")
        self.assertEqual(result.exit_code, 0, result.output_excerpt)
        self.assertEqual(self.offsets(result)[:2], ("7000", "7000"))
        self.assertEqual(self.offsets(result)[2], "-", "the caller supplied both names: no suppression marker is added")
        self.assertEqual(result.output_excerpt.count("OCX_PORT_OFFSET is deprecated"), 1)

    def test_an_existing_marker_is_extended_not_replaced(self) -> None:
        result = self.run_nested(PITLOOP_SETTINGS_MIRRORED="DB_PATH", PITLOOP_DB_PATH="/x/y.db", OCX_DB_PATH="/x/y.db")
        self.assertEqual(result.exit_code, 0, result.output_excerpt)
        self.assertEqual(self.offsets(result)[2], "DB_PATH,PORT_OFFSET")

    def test_conflicting_caller_names_raise_before_anything_starts(self) -> None:
        from ocx import verifier
        runner = mock.Mock()
        with mock.patch.dict(os.environ, {"PITLOOP_PORT_OFFSET": "5500", "OCX_PORT_OFFSET": "900"}), \
                mock.patch("subprocess.Popen") as popen:
            with self.assertRaises(config.SettingConflictError) as caught:
                verifier.run_shell_check("c", "true", self.root, port_offset=self.COMPUTED, runner=subprocess.run)
        popen.assert_not_called()
        runner.assert_not_called()
        self.assertIn("PITLOOP_PORT_OFFSET", str(caught.exception))
        self.assertNotIn("5500", str(caught.exception))
        self.assertNotIn("900", str(caught.exception))

    def test_no_offset_leaves_the_environment_untouched(self) -> None:
        from ocx import verifier
        seen: dict[str, str | None] = {}

        def fake_popen(argv, **kwargs):
            seen.update({name: kwargs["env"].get(name) for name in ("PITLOOP_PORT_OFFSET", "OCX_PORT_OFFSET")})
            process = mock.Mock(returncode=0)
            process.communicate.return_value = ("", "")
            return process

        with mock.patch("subprocess.Popen", side_effect=fake_popen):
            verifier.run_shell_check("n", "true", self.root)
        self.assertEqual(seen, {"PITLOOP_PORT_OFFSET": None, "OCX_PORT_OFFSET": None})


class TmuxPlannerClearShellTests(IsolatedCase):
    """R4: the unrestricted tmux shell drops EVERY inherited planner address, under both names."""

    NAMES = ("PITLOOP_PLANNER_PANE", "PITLOOP_PLANNER_SESSION", "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION")
    STALE = {"PITLOOP_PLANNER_PANE": "w1:pSTALE", "PITLOOP_PLANNER_SESSION": "stale-sess",
             "OCX_PLANNER_PANE": "w1:pSTALE", "OCX_PLANNER_SESSION": "stale-sess"}

    def worker_sees(self, plan_env: dict[str, str]) -> dict[str, str | None]:
        """Run the generated shell command for real; return the four planner variables the worker sees."""
        import sys
        from ocx.backends import build_tmux_shell_command
        probe = "import json, os; print(json.dumps({n: os.environ.get(n) for n in %r}))" % (self.NAMES,)
        plan = SimpleNamespace(argv=(sys.executable, "-c", probe), cwd=str(self.root), env=dict(plan_env))
        command = build_tmux_shell_command(plan, restricted=False)
        done = subprocess.run(command, shell=True, cwd=self.root, capture_output=True, text=True, timeout=60,
                              env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(self.root), **self.STALE})
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.strip().splitlines()[-1])

    def test_stale_planner_addresses_never_reach_a_worker_without_a_planner(self) -> None:
        seen = self.worker_sees({"PITLOOP_ROLE": "executor", "OCX_ROLE": "executor"})
        self.assertEqual(seen, {name: None for name in self.NAMES})

    def test_the_plan_address_wins_under_both_names(self) -> None:
        seen = self.worker_sees({"PITLOOP_PLANNER_PANE": "w2:pPLAN", "PITLOOP_PLANNER_SESSION": "plan-sess",
                                 "OCX_PLANNER_PANE": "w2:pPLAN", "OCX_PLANNER_SESSION": "plan-sess"})
        self.assertEqual(seen, {"PITLOOP_PLANNER_PANE": "w2:pPLAN", "PITLOOP_PLANNER_SESSION": "plan-sess",
                                "OCX_PLANNER_PANE": "w2:pPLAN", "OCX_PLANNER_SESSION": "plan-sess"})

    def test_a_pitloop_only_plan_address_wins_and_leaves_no_stale_legacy_name(self) -> None:
        seen = self.worker_sees({"PITLOOP_PLANNER_PANE": "w2:pPLAN", "PITLOOP_PLANNER_SESSION": "plan-sess"})
        self.assertEqual(seen, {"PITLOOP_PLANNER_PANE": "w2:pPLAN", "PITLOOP_PLANNER_SESSION": "plan-sess",
                                "OCX_PLANNER_PANE": None, "OCX_PLANNER_SESSION": None})

    def test_a_legacy_only_plan_address_wins_and_leaves_no_stale_native_name(self) -> None:
        seen = self.worker_sees({"OCX_PLANNER_PANE": "w2:pPLAN", "OCX_PLANNER_SESSION": "plan-sess"})
        self.assertEqual(seen, {"PITLOOP_PLANNER_PANE": None, "PITLOOP_PLANNER_SESSION": None,
                                "OCX_PLANNER_PANE": "w2:pPLAN", "OCX_PLANNER_SESSION": "plan-sess"})


if __name__ == "__main__":
    unittest.main()
