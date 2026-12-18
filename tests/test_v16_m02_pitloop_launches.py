"""v1.6 M02: Pitloop-first launch paths, generated commands, and temporary ocx/ocx2 aliases.

Every test runs with recording fake `ocx` and `ocx2` executables on PATH. A fake that is ever
called writes a marker file, and `tearDown` fails the test when a marker exists.
"""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ocx import cli as ocx_cli
from ocx.adapters import CodexAdapter, build_headless_argv
from ocx.backends import (
    ExecutorPoolBackend,
    PitloopUnavailableError,
    resolve_pitloop_command,
)
from ocx.contracts import TaskContract, build_contract, render_pointer_prompt
from ocx.harness_sync import _GEMINI_HOOK_SCRIPT, sync_harnesses
from ocx.routing_policy import resolve_delegation
from ocx.shunt import evaluate_pre_tool_use
from ocx.state_machine import TaskStateMachine

LEGACY_NAMES = ("ocx", "ocx2")


class PitloopFirstTestCase(unittest.TestCase):
    """Puts recording fake legacy executables on PATH; optionally a fake `pitloop`."""

    with_pitloop = True

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="pitloop-m02-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.fake_bin = self.root / "fakebin"
        self.fake_bin.mkdir()
        self.marker_dir = self.root / "markers"
        self.marker_dir.mkdir()
        for name in LEGACY_NAMES:
            script = self.fake_bin / name
            script.write_text(
                f"#!/bin/sh\necho called > {shlex.quote(str(self.marker_dir / name))}\nexit 97\n",
                encoding="utf-8",
            )
            script.chmod(0o755)
        path_dirs = [str(self.fake_bin)]
        self.pitloop_path: Path | None = None
        if self.with_pitloop:
            pitloop_dir = self.root / "pitloopbin"
            pitloop_dir.mkdir()
            self.pitloop_path = pitloop_dir / "pitloop"
            self.pitloop_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            self.pitloop_path.chmod(0o755)
            path_dirs.append(str(pitloop_dir))
        # No sibling `pitloop` can exist next to this fake interpreter path.
        self.fake_python = self.root / "pybin" / "python3"
        env = mock.patch.dict(os.environ, {"PATH": os.pathsep.join([*path_dirs, "/usr/bin", "/bin"])})
        env.start()
        self.addCleanup(env.stop)
        for name in ("PITLOOP_ALLOW_MODULE_FALLBACK", "PITLOOP_PROFILE", "PITLOOP_PROFILES_PATH"):
            os.environ.pop(name, None)
        executable = mock.patch.object(sys, "executable", str(self.fake_python))
        executable.start()
        self.addCleanup(executable.stop)
        self.addCleanup(self.assert_legacy_never_called)

    def assert_legacy_never_called(self) -> None:
        called = sorted(p.name for p in self.marker_dir.iterdir())
        self.assertEqual(called, [], f"legacy executables were invoked: {called}")


class ResolvePitloopCommandTests(PitloopFirstTestCase):
    def test_resolves_pitloop_on_path_not_legacy_names(self) -> None:
        self.assertEqual(resolve_pitloop_command(), [str(self.pitloop_path)])

    def test_resolves_sibling_of_interpreter(self) -> None:
        sibling_dir = self.root / "venvbin"
        sibling_dir.mkdir()
        sibling = sibling_dir / "pitloop"
        sibling.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        sibling.chmod(0o755)
        command = resolve_pitloop_command(
            which=lambda name: None, executable=str(sibling_dir / "python3"),
        )
        self.assertEqual(command, [str(sibling)])


class MissingPitloopTests(PitloopFirstTestCase):
    with_pitloop = False

    def test_missing_pitloop_raises_actionable_error_without_legacy_fallback(self) -> None:
        with self.assertRaises(PitloopUnavailableError) as caught:
            resolve_pitloop_command()
        message = str(caught.exception)
        self.assertIn("pitloop", message)
        self.assertIn("PITLOOP_ALLOW_MODULE_FALLBACK", message)
        self.assertIn("never falls back", message)

    def test_module_fallback_only_when_explicitly_allowed(self) -> None:
        probe = mock.patch("ocx.backends._pitloop_module_importable", return_value=True)
        probe.start()
        self.addCleanup(probe.stop)
        self.assertEqual(
            resolve_pitloop_command(allow_module_fallback=True),
            [str(self.fake_python), "-m", "pitloop"],
        )
        with mock.patch.dict(os.environ, {"PITLOOP_ALLOW_MODULE_FALLBACK": "1"}):
            self.assertEqual(resolve_pitloop_command()[1:], ["-m", "pitloop"])
        with mock.patch.dict(os.environ, {"PITLOOP_ALLOW_MODULE_FALLBACK": "0"}):
            with self.assertRaises(PitloopUnavailableError):
                resolve_pitloop_command()

    REAL_PYTHON = "/opt/homebrew/bin/python3" if Path("/opt/homebrew/bin/python3").exists() else "/usr/bin/python3"

    @property
    def src_dir(self) -> str:
        return str(Path(ocx_cli.__file__).resolve().parents[1])

    def test_source_checkout_fallback_runs_in_a_clean_pane_environment(self) -> None:
        command = resolve_pitloop_command(
            allow_module_fallback=True, which=lambda name: None, executable=self.REAL_PYTHON,
            pythonpath=self.src_dir,
        )
        self.assertIn("-m", command)
        self.assertEqual(command[-2:], ["-m", "pitloop"])
        clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
        self.assertNotIn("PYTHONPATH", clean_env)
        with tempfile.TemporaryDirectory(prefix="pitloop-pane-") as pane_cwd:
            done = subprocess.run(
                [*command, "--version"], env=clean_env, cwd=pane_cwd, capture_output=True, text=True,
            )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("pitloop", done.stdout)

    def test_fallback_that_cannot_import_pitloop_fails_closed(self) -> None:
        with mock.patch("ocx.backends._pitloop_module_importable", return_value=False):
            with self.assertRaises(PitloopUnavailableError) as caught:
                resolve_pitloop_command(
                    allow_module_fallback=True, which=lambda name: None, executable=self.REAL_PYTHON,
                    pythonpath=self.src_dir,
                )
        self.assertIn("clean pane environment", str(caught.exception))
        # A nonexistent interpreter can never import pitloop either.
        with self.assertRaises(PitloopUnavailableError):
            resolve_pitloop_command(allow_module_fallback=True, which=lambda name: None)

    def test_pool_backend_unimportable_fallback_refuses_before_claim_or_pane(self) -> None:
        runner = mock.Mock()
        backend = ExecutorPoolBackend(tab_substr="executor", runner=runner)
        plan = SimpleNamespace(
            executor="claude", model="m", herdr_kind="claude", env={"PYTHONPATH": self.src_dir},
        )
        with mock.patch.dict(os.environ, {"PITLOOP_ALLOW_MODULE_FALLBACK": "1"}), \
                mock.patch("ocx.backends._pitloop_module_importable", return_value=False), \
                mock.patch("ocx.herdr.find_free_executor_pool_pane") as find_pane:
            with self.assertRaises(PitloopUnavailableError):
                backend.launch(plan, task_id="task-1")
        find_pane.assert_not_called()
        runner.assert_not_called()

    def test_pool_backend_forwards_pythonpath_for_source_checkout_fallback(self) -> None:
        sent: list[list[str]] = []

        def runner(command, **kwargs):  # type: ignore[no-untyped-def]
            sent.append(list(command))
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        backend = ExecutorPoolBackend(tab_substr="executor", runner=runner)
        plan = SimpleNamespace(
            executor="claude", model="m", herdr_kind="claude", env={"PYTHONPATH": self.src_dir},
        )
        slot = {"session": "s1", "pane_id": "p1", "tab_label": "executor"}

        def probe(python: str, pythonpath: str | None) -> bool:
            return pythonpath == self.src_dir  # importable only with the forwarded path

        with mock.patch.dict(os.environ, {"PITLOOP_ALLOW_MODULE_FALLBACK": "1"}), \
                mock.patch("ocx.backends._pitloop_module_importable", side_effect=probe), \
                mock.patch("ocx.herdr.find_free_executor_pool_pane", return_value=(slot, 1)), \
                mock.patch.object(sys, "executable", self.REAL_PYTHON):
            backend.launch(plan, task_id="task-1")
        typed = [c for c in sent if "pane" in c and "run" in c][0][-1]
        self.assertIn(f"PYTHONPATH={shlex.quote(self.src_dir)}", typed)
        self.assertIn("-m pitloop run task-1", typed)

    def test_pool_backend_refuses_before_touching_any_pane(self) -> None:
        runner = mock.Mock()
        backend = ExecutorPoolBackend(tab_substr="executor", runner=runner)
        plan = SimpleNamespace(executor="claude", model="m", herdr_kind="claude", env={})
        with mock.patch("ocx.herdr.find_free_executor_pool_pane") as find_pane:
            with self.assertRaises(PitloopUnavailableError):
                backend.launch(plan, task_id="task-1")
        find_pane.assert_not_called()
        runner.assert_not_called()

    def test_cli_pool_run_refuses_before_claim_or_launch(self) -> None:
        db, state = self._seed_task("t-missing")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(ExecutorPoolBackend, "launch", autospec=True) as launch, \
                redirect_stdout(out), redirect_stderr(err):
            code = ocx_cli.main(["--db", str(db), "--state-out", str(state), "run", "t-missing", "--pool"])
        self.assertNotEqual(code, 0)
        launch.assert_not_called()
        self.assertIn("pitloop", out.getvalue() + err.getvalue())
        self.assertIn("never falls back", out.getvalue() + err.getvalue())
        with TaskStateMachine(db, state) as machine:
            claims = machine.connection.execute("SELECT COUNT(*) FROM launch_claims").fetchone()[0]
        self.assertEqual(claims, 0)

    def _seed_task(self, task_id: str) -> tuple[Path, Path]:
        db, state = self.root / "pool.db", self.root / "pool-state.json"
        with TaskStateMachine(db, state) as machine:
            machine.create_task(build_contract(
                task_id=task_id, project="demo", repo_root=str(self.root), goal="Pool", executor="claude",
            ))
        return db, state


class PoolLaunchUsesPitloopTests(PitloopFirstTestCase):
    def test_herdr_pool_backend_types_pitloop_into_the_pane(self) -> None:
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, "", ""))
        backend = ExecutorPoolBackend(tab_substr="executor", runner=runner)
        slot = {"session": "pool-session", "pane_id": "w2:p1", "tab_label": "6-executor-sessions"}
        plan = SimpleNamespace(executor="claude", model="m", herdr_kind="claude", env={})
        with mock.patch("ocx.herdr.find_free_executor_pool_pane", return_value=(slot, 1)):
            backend.launch(plan, task_id="task-1")
        typed = runner.call_args_list[0][0][0][6]
        tokens = shlex.split(typed)
        run_at = tokens.index("run")
        self.assertEqual(tokens[run_at - 1], str(self.pitloop_path))
        self.assertNotIn(".local/bin/ocx2", typed)
        for name in LEGACY_NAMES:
            self.assertNotIn(str(self.fake_bin / name), typed)

    def test_cli_pool_run_builds_its_command_from_pitloop(self) -> None:
        db, state = self.root / "pool.db", self.root / "pool-state.json"
        with TaskStateMachine(db, state) as machine:
            machine.create_task(build_contract(
                task_id="t-pool", project="demo", repo_root=str(self.root), goal="Pool", executor="claude",
            ))
        built: list[list[str]] = []

        def launch(backend, plan, *, task_id, wait=False):
            from ocx.schema import BackendHandle

            built.append(backend._ocx_argv_builder("w1:p1"))
            return BackendHandle(backend="pool", pane_id="b:p1")

        err = io.StringIO()
        with mock.patch.object(ExecutorPoolBackend, "launch", autospec=True, side_effect=launch), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            code = ocx_cli.main(["--db", str(db), "--state-out", str(state), "run", "t-pool", "--pool"])
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(built), 1)
        self.assertEqual(built[0][0], str(self.pitloop_path))
        self.assertIn("run", built[0])
        self.assertFalse(any(Path(token).name in LEGACY_NAMES for token in built[0]))


class GeneratedCommandTests(PitloopFirstTestCase):
    def test_codex_notify_argument_is_pitloop(self) -> None:
        contract = TaskContract(task_id="task-001", project="repo-alpha", repo_root="/work/repo-alpha", goal="g")
        plan = CodexAdapter().build_launch_plan(
            replace(contract, executor="codex"), prompt_text="Implement task-001.", base_env={"PATH": "/bin"},
        )
        self.assertIn('notify=["pitloop", "codex-notify"]', plan.argv)
        self.assertIn('notify=["pitloop", "codex-notify"]', build_headless_argv(plan))
        self.assertNotIn("ocx2", " ".join(plan.argv))

    def test_harness_sync_defaults_and_hook_commands_use_pitloop(self) -> None:
        import inspect

        self.assertEqual(inspect.signature(sync_harnesses).parameters["ocx_bin"].default, "pitloop")
        self.assertIn('parser.add_argument("--ocx", default="pitloop")', _GEMINI_HOOK_SCRIPT)
        home, agents = self.root / "home", self.root / "home" / ".agents"
        agents.mkdir(parents=True)
        (agents / "AGENTS.md").write_text("# Rules\n", encoding="utf-8")
        sync_harnesses(home_dir=home, agents_dir=agents)
        settings = (home / ".claude" / "settings.json").read_text(encoding="utf-8")
        self.assertIn("pitloop hook-event", settings)
        self.assertNotIn("ocx2", settings)

    def test_harness_sync_bridge_still_accepts_the_ocx_flag_name(self) -> None:
        # The generated Gemini bridge keeps `--ocx` (v1.6 compatibility) and calls what it is given.
        recorder = self.root / "fake-pitloop"
        record = self.root / "bridge-called.txt"
        recorder.write_text(f"#!/bin/sh\necho \"$@\" > {shlex.quote(str(record))}\n", encoding="utf-8")
        recorder.chmod(0o755)
        script = self.root / "bridge.py"
        script.write_text(_GEMINI_HOOK_SCRIPT, encoding="utf-8")
        done = subprocess.run(
            ["/usr/bin/python3", str(script), "--event", "Stop", "--ocx", str(recorder)],
            input=json.dumps({"session_id": "s"}), capture_output=True, text=True,
            env={"PATH": os.environ["PATH"], "OCX_ROLE": "executor"},
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(record.read_text(encoding="utf-8").strip(), "hook-event")

    def test_shunt_redirect_names_pitloop_bulk_read(self) -> None:
        big = self.root / "big.py"
        big.write_text("line\n" * 500, encoding="utf-8")
        decision = evaluate_pre_tool_use({"tool_name": "Read", "tool_input": {"file_path": big.name}}, cwd=self.root)
        self.assertFalse(decision.allowed)
        self.assertEqual(shlex.split(decision.redirect_command)[0:2], ["pitloop", "bulk-read"])
        self.assertIn("Use pitloop bulk-read", decision.reason)
        self.assertNotIn("ocx2", decision.reason)

    def test_routing_policy_hint_names_pitloop_bulk_read(self) -> None:
        plan = resolve_delegation("bulk-read", harness="claude")
        self.assertTrue(plan.command_hint.startswith("pitloop bulk-read "), plan.command_hint)
        self.assertNotIn("ocx2", plan.command_hint)

    def test_contract_pointer_prompt_names_pitloop_commands(self) -> None:
        contract = TaskContract(task_id="task-001", project="repo-alpha", repo_root="/work/repo-alpha", goal="g")
        prompt = render_pointer_prompt(contract, self.root / "spec.md", full_bytes=10)
        self.assertIn("`pitloop bulk-read`", prompt)
        self.assertIn("`pitloop exec -- <cmd>`", prompt)
        self.assertNotIn("ocx2", prompt)

    def test_exec_error_hint_and_inplace_banner_use_pitloop(self) -> None:
        with self.assertRaisesRegex(ValueError, r"pitloop exec -- pytest -q"):
            ocx_cli._exec(SimpleNamespace(cmd=[]))
        source = Path(ocx_cli.__file__).read_text(encoding="utf-8")
        self.assertIn('f"▸ pitloop · {project_name}', source)
        self.assertNotIn("▸ ocx2", source)


class LegacyAliasTests(PitloopFirstTestCase):
    SECRET = "sk-private-value-12345"

    def run_main(self, argv0: str, *args: str, prog: str | None = None) -> tuple[int, str, str]:
        db = self.root / "data" / "ocx.db"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(sys, "argv", [argv0]), \
                mock.patch.dict(os.environ, {"OCX_DB_PATH": str(db)}), \
                redirect_stdout(out), redirect_stderr(err):
            code = ocx_cli.main(
                ["--db", str(db), "--state-out", str(self.root / "data" / "state.json"), *args], prog=prog,
            )
        return code, out.getvalue(), err.getvalue()

    @property
    def counter_path(self) -> Path:
        return self.root / "data" / "alias-usage.json"

    def counts(self) -> dict[str, int]:
        return json.loads(self.counter_path.read_text(encoding="utf-8"))["counts"]

    def test_both_aliases_forward_warn_on_stderr_and_count(self) -> None:
        for alias in LEGACY_NAMES:
            code, out, err = self.run_main(f"/usr/local/bin/{alias}", "list", "--json")
            self.assertEqual(code, 0, err)
            json.loads(out)  # stdout stays pure JSON
            self.assertIn(f"'{alias}' is deprecated", err)
            self.assertIn("pitloop list", err)
            self.assertNotIn("deprecated", out)
        self.assertEqual(self.counts(), {"ocx:list": 1, "ocx2:list": 1})
        self.run_main("ocx2", "list", "--json")
        self.assertEqual(self.counts()["ocx2:list"], 2)

    def test_pitloop_invocation_never_warns_or_counts(self) -> None:
        code, out, err = self.run_main("/usr/local/bin/pitloop", "list", "--json", prog="pitloop")
        self.assertEqual(code, 0, err)
        self.assertNotIn("deprecated", err)
        self.assertFalse(self.counter_path.exists())
        # Even a process whose argv[0] is a legacy name stays quiet when run as pitloop.
        code, out, err = self.run_main("ocx2", "list", "--json", prog="pitloop")
        self.assertEqual(code, 0, err)
        self.assertEqual(err, "")
        self.assertFalse(self.counter_path.exists())

    def run_exit(self, argv0: str, *args: str, prog: str | None = None) -> tuple[int, str, str]:
        db = self.root / "data" / "ocx.db"
        out, err = io.StringIO(), io.StringIO()
        code = 0
        with mock.patch.object(sys, "argv", [argv0]), \
                mock.patch.dict(os.environ, {"OCX_DB_PATH": str(db)}), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                ocx_cli.main(
                    ["--db", str(db), "--state-out", str(self.root / "data" / "state.json"), *args], prog=prog,
                )
            except SystemExit as parser_exit:
                code = int(parser_exit.code or 0)
        return code, out.getvalue(), err.getvalue()

    def test_aliases_warn_and_count_on_help_and_version_exits(self) -> None:
        cases = (("--help",), ("--version",), ("status", "--help"))
        expected: dict[str, int] = {}
        for alias in LEGACY_NAMES:
            for args in cases:
                code, out, err = self.run_exit(f"/usr/local/bin/{alias}", *args)
                self.assertEqual(code, 0, err)
                self.assertTrue(out.strip(), f"{alias} {args} printed no help/version")
                self.assertIn(f"'{alias}' is deprecated", err)
                self.assertNotIn("deprecated", out)
                route = {"--help": "help", "--version": "version", "status": "status"}[args[0]]
                self.assertIn(f"use 'pitloop {route}' instead", err)
                expected[f"{alias}:{route}"] = 1
        self.assertEqual(self.counts(), expected)
        self.assertNotIn(self.SECRET, self.counter_path.read_text(encoding="utf-8"))

    def test_parser_error_exit_is_not_counted_as_alias_use(self) -> None:
        code, out, err = self.run_exit("ocx", "--no-such-flag")
        self.assertNotEqual(code, 0)
        self.assertFalse(self.counter_path.exists())

    def test_pitloop_help_and_version_stay_quiet(self) -> None:
        for args in (("--help",), ("--version",), ("status", "--help")):
            code, out, err = self.run_exit("/usr/local/bin/pitloop", *args, prog="pitloop")
            self.assertEqual(code, 0, err)
            self.assertTrue(out.strip())
            self.assertNotIn("deprecated", err + out)
            self.assertEqual(err, "")
        self.assertFalse(self.counter_path.exists())

    def test_counter_keeps_only_alias_and_route(self) -> None:
        self.run_main("ocx", "list", "--json", "--project", self.SECRET)
        raw = self.counter_path.read_text(encoding="utf-8")
        self.assertNotIn(self.SECRET, raw)
        self.assertEqual(set(json.loads(raw)), {"schema", "counts"})
        self.assertEqual(set(self.counts()), {"ocx:list"})

    def test_real_process_keeps_stdout_json_clean(self) -> None:
        python = "/opt/homebrew/bin/python3" if Path("/opt/homebrew/bin/python3").exists() else "/usr/bin/python3"
        src = str(Path(ocx_cli.__file__).resolve().parents[1])
        db = self.root / "proc" / "ocx.db"
        for alias in LEGACY_NAMES:
            code = (
                "import sys; sys.argv[0] = %r; from ocx.cli import main; raise SystemExit(main())"
                % f"/somewhere/{alias}"
            )
            done = subprocess.run(
                [python, "-c", code, "--db", str(db), "--state-out", str(db.with_name("s.json")), "list", "--json"],
                capture_output=True, text=True,
                env={"PATH": os.environ["PATH"], "PYTHONPATH": src, "HOME": str(self.root / "home"),
                     "OCX_DB_PATH": str(db)},
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            json.loads(done.stdout)
            self.assertIn(f"'{alias}' is deprecated", done.stderr)
        counts = json.loads((db.parent / "alias-usage.json").read_text(encoding="utf-8"))["counts"]
        self.assertEqual(counts, {"ocx:list": 1, "ocx2:list": 1})


if __name__ == "__main__":
    unittest.main()
