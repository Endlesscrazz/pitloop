"""v1.7 M08: the engine lives in `pitloop`; `ocx` is a one-file alias shim that Pitloop never needs.

Part one checks the source tree and the shim in the checkout. Part two builds a stamped wheel,
installs it outside the checkout, deletes the `ocx` package from one environment, and proves that
Pitloop still works there.
"""

from __future__ import annotations

import ast
import contextlib
import importlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
import zipfile

from tests import test_v16_m07_installed_wheel_gate as gate

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "src"
ENGINE = SRC / "pitloop"
SHIM = SRC / "ocx"
REVISION = "0123456789abcdef0123456789abcdef01234567"
TRIPWIRE = "PITLOOP_OCX_TRIPWIRE_PATH"
MODULES = sorted(path.stem for path in ENGINE.glob("*.py") if not path.stem.startswith("__"))
INITIALIZE = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
    "protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "gate", "version": "0"}}}) + "\n"
SAFE_TOOL_CALL = json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}})


def tripwire_rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


# --------------------------------------------------------------------------- source tree


def legacy_references(text: str, name: str = "<source>") -> list[str]:
    """Every import of `ocx` and every `-m ocx...` module launch in one Python source text."""
    found: list[str] = []
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            names = [node.module or ""]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            # A launch in one string, or the module argument of an argv list. Data names such as
            # "ocx.db" and "ocx.tokens.total" are not modules and stay until M11.
            names = re.findall(r"-m\s+(ocx\b[\w.]*)", node.value)
            names += re.findall(r"^\s*(?:from|import)\s+(ocx\b[\w.]*)", node.value, re.M)
        elif isinstance(node, (ast.List, ast.Tuple)):
            values = [item.value if isinstance(item, ast.Constant) else None for item in node.elts]
            names = [str(after) for before, after in zip(values, values[1:]) if before == "-m"]
        else:
            continue
        found += [f"{name}:{node.lineno}: {item}" for item in names if item == "ocx" or item.startswith("ocx.")]
    return found


class SourceTreeTests(unittest.TestCase):
    def test_engine_never_refers_to_the_ocx_package(self) -> None:
        sources = sorted(ENGINE.rglob("*.py"))
        self.assertGreaterEqual(len(sources), 67)
        hits: list[str] = []
        for path in sources:
            text = path.read_text(encoding="utf-8")
            hits += legacy_references(text, path.name)
            hits += [f"{path.name}: {line.strip()}" for line in text.splitlines()
                     if re.search(r"^\s*(?:from|import)\s+ocx\b|-m[\"',\s]+ocx\.", line)]
        self.assertEqual(hits, [])

    def test_the_guard_catches_each_seeded_form(self) -> None:
        for seeded in ("import ocx", "import ocx.cli as c", "from ocx import cli", "def f():\n    from ocx.store import x",
                       "argv = [exe, '-m', 'ocx.cli']", "command = f'{py} -m ocx.cli hook-event'"):
            with self.subTest(seeded=seeded):
                self.assertTrue(legacy_references(seeded))
        self.assertEqual(legacy_references("name = 'ocx.db'\nfrom . import cli\nimport ocxlike"), [])

    def test_shim_package_is_one_file(self) -> None:
        files = [p.relative_to(SHIM).as_posix() for p in SHIM.rglob("*") if p.is_file() and "__pycache__" not in p.parts]
        self.assertEqual(files, ["__init__.py"])

    def test_bundled_manifests_moved_with_the_engine(self) -> None:
        self.assertEqual({p.stem for p in (ENGINE / "harnesses_data").glob("*.toml")},
                         {"aider", "goose", "ollama", "opencode"})


# --------------------------------------------------------------------------- shim, in process


class AliasIdentityTests(unittest.TestCase):
    def test_every_module_is_the_same_object_under_both_names(self) -> None:
        self.assertTrue({"cli", "herdr", "hooks", "guardrails", "state_machine"} <= set(MODULES))
        for name in MODULES:
            with self.subTest(module=name):
                alias = importlib.import_module(f"ocx.{name}")
                self.assertIs(alias, importlib.import_module(f"pitloop.{name}"))
                self.assertIs(sys.modules[f"ocx.{name}"], sys.modules[f"pitloop.{name}"])
                self.assertEqual((alias.__name__, alias.__package__), (f"pitloop.{name}", "pitloop"))
                self.assertEqual((alias.__spec__.name, alias.__spec__.parent), (f"pitloop.{name}", "pitloop"))

    def test_patching_the_old_name_patches_the_engine(self) -> None:
        import pitloop.cli
        import pitloop.hooks

        real = pitloop.cli._list
        with mock.patch("ocx.cli._list", return_value=41) as fake:
            self.assertIs(pitloop.cli._list, fake)
            self.assertEqual(pitloop.cli._list(None), 41)
        self.assertIs(pitloop.cli._list, real)
        with mock.patch("ocx.hooks.default_db_path", return_value=Path("x.db")):
            self.assertEqual(pitloop.hooks.default_db_path(), Path("x.db"))

    def test_top_level_names_forward_to_pitloop(self) -> None:
        import ocx
        import pitloop

        self.assertEqual(ocx.__path__, [])
        self.assertEqual(ocx.__version__, pitloop.__version__)
        self.assertIs(ocx.build_identity, pitloop.build_identity)
        self.assertIs(ocx.main, pitloop.main)
        self.assertIs(ocx.cli, sys.modules["pitloop.cli"])
        self.assertTrue({"__version__", "build_identity", "main"} <= set(dir(ocx)))
        with self.assertRaises(AttributeError):
            ocx.no_such_name
        with self.assertRaisesRegex(ModuleNotFoundError, "ocx.no_such_module"):
            importlib.import_module("ocx.no_such_module")

    def test_reloading_the_shim_keeps_one_finder(self) -> None:
        import ocx

        importlib.reload(ocx)
        importlib.reload(ocx)
        self.assertEqual([type(f).__name__ for f in sys.meta_path].count("_OcxAliasFinder"), 1)
        self.assertIs(importlib.import_module("ocx.cli"), importlib.import_module("pitloop.cli"))


class ForeignProgramNameTests(unittest.TestCase):
    """prog=None under an argv[0] that is no known launcher is Pitloop, not a legacy alias."""

    def run_main(self, argv0: str, *args: str) -> tuple[str, str, list[str]]:
        from pitloop import cli

        with tempfile.TemporaryDirectory(prefix="pitloop-m08-") as tmp:
            out, err = io.StringIO(), io.StringIO()
            env = {"PATH": os.environ["PATH"], "HOME": tmp, "PITLOOP_DB_PATH": str(Path(tmp) / "data" / "ocx.db")}
            with mock.patch.object(sys, "argv", [argv0]), mock.patch.dict(os.environ, env, clear=True), \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                    self.assertRaises(SystemExit) as stopped:
                cli.main(list(args), prog=None)
            self.assertIn(stopped.exception.code, (0, None))
            written = [p.name for p in Path(tmp).rglob("*") if p.is_file()]
        return out.getvalue(), err.getvalue(), written

    def test_foreign_argv0_is_pitloop_without_warning_or_counter(self) -> None:
        for argv0 in ("/usr/local/bin/foreign-tool", ""):
            for flag, expected in (("--version", "pitloop "), ("--help", "usage: pitloop ")):
                with self.subTest(argv0=argv0, flag=flag):
                    out, err, written = self.run_main(argv0, flag)
                    self.assertTrue(out.startswith(expected), out[:80])
                    self.assertEqual(err, "")
                    self.assertEqual(written, [])

    def test_legacy_argv0_keeps_the_ocx_name_warning_and_counter(self) -> None:
        for argv0 in ("/usr/local/bin/ocx", "ocx2", "ocx2.exe"):
            with self.subTest(argv0=argv0):
                out, err, written = self.run_main(argv0, "--version")
                self.assertTrue(out.startswith("ocx "), out)
                self.assertIn("is deprecated", err)
                self.assertIn("alias-usage.json", written)


# --------------------------------------------------------------------------- shim, in a fresh process


class ShimProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="pitloop-m08-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def python(self, *args: str, stdin: str = "", **extra: str) -> subprocess.CompletedProcess:
        # No herdr, tmux or harness on PATH, and no inherited setting: nothing live is reachable.
        env = {"PATH": "/usr/bin:/bin", "HOME": str(self.root), "PYTHONPATH": str(SRC),
               "PYTHONDONTWRITEBYTECODE": "1", "LANG": "C.UTF-8", **extra}
        done = subprocess.run([sys.executable, *args], input=stdin, cwd=self.root, env=env,
                              capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, f"{args}\nstdout={done.stdout}\nstderr={done.stderr}")
        return done

    def test_lazy_relative_imports_after_an_alias_import_raise_no_warning(self) -> None:
        code = (
            "import importlib\n"
            f"for name in {MODULES!r}:\n"
            "    module = importlib.import_module('ocx.' + name)\n"
            "    exec('from . import schema\\nfrom .config import load_config', vars(module))\n"
        )
        done = self.python("-W", "error::DeprecationWarning", "-W", "error::ImportWarning", "-c", code)
        self.assertEqual((done.stdout, done.stderr), ("", ""))

    def test_importing_pitloop_stays_light_and_never_loads_ocx(self) -> None:
        code = (
            "import sys, pitloop\n"
            "assert pitloop.__version__ and not {'pitloop.cli', 'pitloop.store'} & set(sys.modules)\n"
            "from pitloop import __version__, main\n"
            "import pitloop.cli\n"
            "assert main is pitloop.cli.main and 'ocx' not in sys.modules\n"
        )
        self.python("-c", code)

    def test_every_engine_module_imports_while_ocx_is_blocked(self) -> None:
        code = (
            "import importlib, sys\n"
            "sys.modules['ocx'] = None\n"
            f"for name in {MODULES!r}:\n"
            "    importlib.import_module('pitloop.' + name)\n"
            "assert not [name for name in sys.modules if name.startswith('ocx.')]\n"
        )
        self.python("-c", code)

    def test_module_launch_names_itself_by_package(self) -> None:
        for module, prog in (("ocx.cli", "ocx"), ("pitloop.cli", "pitloop"), ("pitloop", "pitloop")):
            with self.subTest(module=module):
                done = self.python("-m", module, "--version")
                self.assertRegex(done.stdout, rf"\A{prog} \d+\.\d+\.\d+ \([^)]+\)\n\Z")
                self.assertEqual(done.stderr, "")

    def test_ocx_cli_list_prints_only_json(self) -> None:
        done = self.python("-m", "ocx.cli", "list", "--json")
        self.assertEqual(json.loads(done.stdout), [])
        self.assertEqual(done.stderr, "")

    def test_an_old_persisted_hook_command_still_works(self) -> None:
        for event in ({"hook_event_name": "Stop"},
                      {"hook_event_name": "Notification", "notification_type": "permission_prompt"}):
            with self.subTest(event=event):
                done = self.python("-m", "ocx.cli", "hook-event", stdin=json.dumps(event))
                self.assertEqual((done.stdout, done.stderr), ("", ""))

    def test_ocx_hooks_flushes_a_queue_file(self) -> None:
        queue = self.root / "pings.json"
        queue.write_text("[]", encoding="utf-8")
        done = self.python("-m", "ocx.hooks", "--flush-pings", "--pane", "w1:p1", "--queue-path", str(queue),
                           "--max-attempts", "1", "--interval-sec", "0")
        self.assertEqual((done.stdout, done.stderr), ("", ""))

    def test_ocx_delegate_runner_reports_on_stderr_only(self) -> None:
        done = self.python("-m", "ocx.delegate_runner", "--db", str(self.root / "jobs.db"), "--profile", "")
        self.assertEqual(done.stdout, "")
        self.assertEqual(json.loads(done.stderr)["outcomes"], [])

    def test_tripwire_logs_imports_and_module_runs_without_touching_stdout(self) -> None:
        log = self.root / "tripwire.jsonl"
        done = self.python("-c", "import ocx.cli", **{TRIPWIRE: str(log)})
        self.assertEqual((done.stdout, done.stderr), ("", ""))
        rows = tripwire_rows(log)
        self.assertEqual([(r["channel"], r["target"]) for r in rows], [("import", "ocx"), ("import", "ocx.cli")])
        for row in rows:
            self.assertEqual(set(row), {"ts", "channel", "target"})
            self.assertGreater(row["ts"], 0)
        log.unlink()
        for module, args in (("ocx.cli", ("list", "--json")), ("ocx.delegate_runner", ("--db", "jobs.db", "--profile", ""))):
            with self.subTest(module=module):
                done = self.python("-m", module, *args, **{TRIPWIRE: str(log)})
                self.assertIn(("run", module), [(r["channel"], r["target"]) for r in tripwire_rows(log)])
                if module == "ocx.cli":
                    self.assertEqual(json.loads(done.stdout), [])
                else:
                    self.assertEqual(done.stdout, "")

    def test_tripwire_never_breaks_a_run_and_pitloop_never_trips_it(self) -> None:
        for bad in (str(self.root), str(self.root / "absent" / "log"), "/dev/stdout", "/dev/fd/1"):
            with self.subTest(path=bad):
                done = self.python("-m", "ocx.cli", "list", "--json", **{TRIPWIRE: bad})
                self.assertEqual(json.loads(done.stdout), [])
        log = self.root / "quiet.jsonl"
        self.python("-m", "pitloop", "list", "--json", **{TRIPWIRE: str(log)})
        self.assertFalse(log.exists())


# --------------------------------------------------------------------------- installed wheel


def setUpModule() -> None:
    """Build one stamped wheel and install it twice: with the shim, and with `ocx` deleted."""
    global WHEEL, WITH_SHIM, WITHOUT_SHIM
    root = Path(tempfile.mkdtemp(prefix="pitloop-m08-wheel-")).resolve()
    unittest.addModuleCleanup(shutil.rmtree, root, ignore_errors=True)
    # Stamp a copy, the way the release job does, so the checkout never holds a revision file.
    source = root / "source"
    shutil.copytree(SRC, source / "src", ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy2(REPO / name, source / name)
    (source / "src" / "pitloop" / "_revision.txt").write_text(REVISION + "\n", encoding="utf-8")
    with mock.patch.multiple(gate, REPO=source, PYPROJECT=source / "pyproject.toml"):
        WHEEL = gate.build_wheel(root)
    WITH_SHIM, WITHOUT_SHIM = root / "with-shim", root / "without-shim"
    for venv in (WITH_SHIM, WITHOUT_SHIM):
        gate.install_wheel(WHEEL, venv)
    shutil.rmtree(site_packages(WITHOUT_SHIM) / "ocx")
    root_patch = mock.patch.object(gate, "_ROOT", root)  # gate.Home makes its homes here
    root_patch.start()
    unittest.addModuleCleanup(root_patch.stop)


def site_packages(venv: Path) -> Path:
    done = subprocess.run([str(venv / "bin" / "python"), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                          capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, check=True)
    return Path(done.stdout.strip()).resolve()


class InstalledCase(unittest.TestCase):
    venv: Path

    def home_run(self, home: gate.Home, args: list[str], *, stdin: str = "", rc: int = 0) -> subprocess.CompletedProcess:
        path = [str(self.venv / "bin"), gate._git_dir(), "/usr/bin", "/bin"]
        done = subprocess.run([str(self.venv / "bin" / args[0]), *args[1:]], input=stdin, cwd=home.cwd,
                              env=home.env(path=path), capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, rc, f"{args}\nstdout={done.stdout}\nstderr={done.stderr}")
        self.assertNotIn("Traceback", done.stderr)
        return done


class StampedWheelTests(InstalledCase):
    def setUp(self) -> None:
        self.venv = WITH_SHIM

    def test_wheel_ships_the_stamp_with_the_engine(self) -> None:
        with zipfile.ZipFile(WHEEL) as archive:
            names = set(archive.namelist())
            self.assertEqual(archive.read("pitloop/_revision.txt").decode().strip(), REVISION)
        self.assertEqual({name for name in names if name.startswith("ocx/")}, {"ocx/__init__.py"})
        self.assertFalse((ENGINE / "_revision.txt").exists(), "the test must not stamp the checkout")

    def test_all_three_console_scripts_report_the_wheel_revision(self) -> None:
        version = gate.read_pyproject()["project"]["version"]
        for script, prog in (("pitloop", "pitloop"), ("ocx", "ocx"), ("ocx2", "ocx")):
            with self.subTest(script=script):
                done = self.home_run(gate.Home(self, script), [script, "--version"])
                self.assertEqual(done.stdout, f"{prog} {version} (wheel revision {REVISION})\n")
                if script == "pitloop":
                    self.assertEqual(done.stderr, "")
                else:
                    self.assertIn(f"warning: '{script}' is deprecated", done.stderr)


class PitloopWithoutOcxTests(InstalledCase):
    """M08 negative control: the installed `ocx` package is gone and Pitloop does not notice."""

    def setUp(self) -> None:
        self.venv = WITHOUT_SHIM
        self.home = gate.Home(self, "no-ocx")
        self.version_line = f"pitloop {gate.read_pyproject()['project']['version']} (wheel revision {REVISION})\n"

    def pitloop(self, *args: str, stdin: str = "", rc: int = 0) -> subprocess.CompletedProcess:
        done = self.home_run(self.home, ["pitloop", *args], stdin=stdin, rc=rc)
        self.assertNotIn("deprecated", done.stderr)
        return done

    def test_00_the_control_is_real(self) -> None:
        self.assertFalse((site_packages(self.venv) / "ocx").exists())
        self.home_run(self.home, ["python", "-c", "import importlib.util as u; assert u.find_spec('ocx') is None"])
        broken = self.home_run(self.home, ["python", "-c", "import sys\ntry:\n    import ocx\nexcept ImportError:\n    sys.exit(7)"], rc=7)
        self.assertEqual(broken.stdout, "")

    def test_version_and_help(self) -> None:
        self.assertEqual(self.pitloop("--version").stdout, self.version_line)
        self.assertTrue(self.pitloop("--help").stdout.startswith("usage: pitloop "))

    def test_version_and_models_with_ocx_blocked_in_process(self) -> None:
        for args in (["--version"], ["models", "--json"]):
            code = ("import sys; sys.modules['ocx'] = None; sys.argv[0] = 'pitloop'; "
                    "from pitloop.cli import main; raise SystemExit(main())")
            done = self.home_run(self.home, ["python", "-c", code, *args])
            if args == ["--version"]:
                self.assertEqual(done.stdout, self.version_line)
            else:
                self.assertTrue(json.loads(done.stdout))

    def test_doctor_and_models(self) -> None:
        ready = json.loads(self.pitloop("doctor", "--headless", "--json").stdout)
        self.assertTrue(ready["headless_ready"], ready)
        # Plain `doctor` runs in full too; it exits 1 here because an empty home has no harness hooks yet.
        self.assertIn("Core headless workflow [READY]", self.pitloop("doctor", rc=1).stdout)
        self.assertTrue(json.loads(self.pitloop("models", "--json").stdout))

    def test_mcp_initialize_handshake(self) -> None:
        reply = json.loads(self.pitloop("mcp", stdin=INITIALIZE).stdout)
        self.assertEqual((reply["id"], reply["result"]["serverInfo"]["name"]), (1, "pitloop"))

    def test_pre_tool_hook(self) -> None:
        done = self.pitloop("hook", "--event", "pre-tool", stdin=SAFE_TOOL_CALL)
        self.assertNotIn("deny", done.stdout)
        self.assertNotIn("guardrail error", done.stdout + done.stderr)

    def test_cut_then_verify(self) -> None:
        repo = gate.make_git_repo(self.home)
        cut = json.loads(self.pitloop("cut", "task-one", "--repo", str(repo), "--tier", "1", "--goal", "add b",
                                      "--acceptance", "test -f b.txt", "--allow", "b.txt", "--json").stdout)
        worktree = Path(cut["task"]["worktree"])
        (worktree / "b.txt").write_text("b\n", encoding="utf-8")
        env = self.home.env(path=[gate._git_dir(), "/usr/bin", "/bin"])
        for args in (["add", "b.txt"], ["commit", "-qm", "add b"]):
            subprocess.run(["git", *args], cwd=worktree, env=env, check=True, capture_output=True)
        report = json.loads(self.pitloop("verify", "task-one", "--project", "repo", "--json").stdout)["report"]
        self.assertTrue(report["passed"], report)
        self.assertEqual(report["changed_files"], ["b.txt"])


if __name__ == "__main__":
    unittest.main()
