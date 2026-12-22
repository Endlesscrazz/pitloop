"""M07 installed-wheel gate: a real wheel, installed outside the checkout, run from clean homes.

The wheel is built here from pyproject.toml with only the standard library (tomllib, zipfile,
hashlib, base64), so the gate needs no setuptools and no network. It is installed with
"pip --python <venv> install --no-deps --no-index" into a venv made with --without-pip. Every
check then runs with a temporary cwd and HOME, PYTHONPATH unset, planner notification off, and
(in the Pitloop-only workflow) no ocx or ocx2 executable and no OCX_* variable at all.
"""

from __future__ import annotations

import base64
import fnmatch
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile

REPO = Path(__file__).resolve().parents[1]
PYPROJECT = REPO / "pyproject.toml"
_ROOT: Path | None = None
_WHEEL: Path | None = None
_VENV: Path | None = None
_SITE: Path | None = None


# --------------------------------------------------------------------------- wheel builder


def _b64(digest: bytes) -> str:
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _normalized(name: str) -> str:
    return name.replace("-", "_").replace(".", "_")


def read_pyproject() -> dict:
    with PYPROJECT.open("rb") as handle:
        return tomllib.load(handle)


def collect_wheel_files(config: dict) -> dict[str, bytes]:
    """Every file a setuptools build of this pyproject would ship, keyed by wheel path."""
    setuptools = config["tool"]["setuptools"]
    roots = [REPO / where for where in setuptools["packages"]["find"]["where"]]
    files: dict[str, bytes] = {}
    for root in roots:
        for init in sorted(root.rglob("__init__.py")):
            if "__pycache__" in init.parts:
                continue
            package = init.parent
            for source in sorted(package.glob("*.py")):
                files[source.relative_to(root).as_posix()] = source.read_bytes()
    for package, patterns in setuptools["package-data"].items():
        package_dir = next((root / package.replace(".", "/") for root in roots
                            if (root / package.replace(".", "/") / "__init__.py").is_file()), None)
        if package_dir is None:
            raise AssertionError(f"package-data names a package that is not in src: {package}")
        for pattern in patterns:
            matches = sorted(path for path in package_dir.glob(pattern) if path.is_file())
            # _revision.txt is stamped by a release build; a checkout need not hold it.
            if not matches and pattern != "_revision.txt":
                raise AssertionError(f"package-data {package}:{pattern} matches no file")
            for path in matches:
                files[path.relative_to(package_dir.parent).as_posix()] = path.read_bytes()
    return files


def metadata_text(project: dict) -> str:
    lines = ["Metadata-Version: 2.4", f"Name: {project['name']}", f"Version: {project['version']}",
             f"Summary: {project['description']}"]
    lines += [f"Keywords: {','.join(project.get('keywords', []))}"] if project.get("keywords") else []
    lines += [f"License-Expression: {project['license']}"] if project.get("license") else []
    lines += [f"License-File: {name}" for name in project.get("license-files", [])]
    lines += [f"Classifier: {item}" for item in project.get("classifiers", [])]
    lines += [f"Requires-Python: {project['requires-python']}"]
    lines += [f"Requires-Dist: {item}" for item in project.get("dependencies", [])]
    return "\n".join(lines) + "\n\n"


def build_wheel(destination: Path) -> Path:
    """Write a PEP 427 wheel for this checkout's pyproject.toml; return its path."""
    config = read_pyproject()
    project = config["project"]
    files = collect_wheel_files(config)
    dist_info = f"{_normalized(project['name'])}-{project['version']}.dist-info"
    entry_points = "[console_scripts]\n" + "".join(
        f"{name} = {target}\n" for name, target in sorted(project["scripts"].items()))
    files[f"{dist_info}/METADATA"] = metadata_text(project).encode()
    files[f"{dist_info}/WHEEL"] = (
        "Wheel-Version: 1.0\nGenerator: pitloop-m07-gate\nRoot-Is-Purelib: true\nTag: py3-none-any\n").encode()
    files[f"{dist_info}/entry_points.txt"] = entry_points.encode()
    for name in project.get("license-files", []):
        if (REPO / name).is_file():
            files[f"{dist_info}/licenses/{name}"] = (REPO / name).read_bytes()
    record = [f"{path},sha256={_b64(hashlib.sha256(data).digest())},{len(data)}" for path, data in sorted(files.items())]
    record.append(f"{dist_info}/RECORD,,")
    files[f"{dist_info}/RECORD"] = ("\n".join(record) + "\n").encode()
    wheel = destination / f"{_normalized(project['name'])}-{project['version']}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        for path, data in sorted(files.items()):
            archive.writestr(zipfile.ZipInfo(path, (2026, 1, 1, 0, 0, 0)), data)
    return wheel


def install_wheel(wheel: Path, venv: Path) -> None:
    """Install into a fresh venv with the host pip; the venv itself has no pip, and no index is used."""
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(venv)], check=True, capture_output=True)
    python = venv / "bin" / "python"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(venv.parent / "pip-home"), "PIP_NO_INDEX": "1",
           "PIP_DISABLE_PIP_VERSION_CHECK": "1", "PIP_NO_CACHE_DIR": "1", "TMPDIR": str(venv.parent)}
    (venv.parent / "pip-home").mkdir(exist_ok=True)
    done = subprocess.run(
        [sys.executable, "-m", "pip", "--python", str(python), "install", "--no-deps", "--no-index",
         "--no-cache-dir", str(wheel)], capture_output=True, text=True, env=env, timeout=300)
    if done.returncode != 0:
        raise AssertionError(f"pip install of the built wheel failed:\n{done.stdout}\n{done.stderr}")


def setUpModule() -> None:
    global _ROOT, _WHEEL, _VENV
    _ROOT = Path(tempfile.mkdtemp(prefix="pitloop-m07-")).resolve()
    _WHEEL = build_wheel(_ROOT)
    _VENV = _ROOT / "venv"
    install_wheel(_WHEEL, _VENV)


def tearDownModule() -> None:
    if _ROOT is not None:
        shutil.rmtree(_ROOT, ignore_errors=True)



# --------------------------------------------------------------------------- run helpers

GIT_IDENTITY = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Gate", "GIT_AUTHOR_EMAIL": "gate@example.invalid",
    "GIT_COMMITTER_NAME": "Gate", "GIT_COMMITTER_EMAIL": "gate@example.invalid",
}
PRIMARY_VERBS = ("init", "cut", "run", "verify", "review", "accept", "clean", "status", "loop", "insights")


def _git_dir() -> str:
    found = shutil.which("git", path="/usr/bin:/bin:/opt/homebrew/bin:/usr/local/bin")
    if found is None:
        raise unittest.SkipTest("git is required for the installed-wheel workflow")
    return str(Path(found).parent)


class Home:
    """One isolated synthetic home with its own cwd and bin directories."""

    def __init__(self, case: unittest.TestCase, name: str) -> None:
        assert _ROOT is not None
        self.root = Path(tempfile.mkdtemp(prefix=name + "-", dir=_ROOT)).resolve()
        self.cwd = self.root / "cwd"
        self.bin = self.root / "bin"
        self.sentinels = self.root / "sentinels"
        for path in (self.cwd, self.bin, self.sentinels):
            path.mkdir()
        self.calls = self.root / "sentinel-calls.log"

    def env(self, *, path: list[str], extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "HOME": str(self.root), "XDG_CONFIG_HOME": str(self.root / ".config"),
            "XDG_DATA_HOME": str(self.root / ".local" / "share"), "XDG_CACHE_HOME": str(self.root / ".cache"),
            "TMPDIR": str(self.root), "PATH": os.pathsep.join(path), "PITLOOP_DISABLE_PLANNER_NOTIFY": "1",
            "LANG": "C.UTF-8", **GIT_IDENTITY, **(extra or {}),
        }
        assert "PYTHONPATH" not in env and not any(key.startswith("OCX_") for key in env), env
        return env

    def add_sentinels(self) -> None:
        """Fake herdr and tmux that only record being called: any call is a live-pane notification."""
        for name in ("herdr", "tmux"):
            script = self.sentinels / name
            script.write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\nexit 1\n')
            script.chmod(0o755)

    def run(self, args: list[str], *, path: list[str], extra: dict[str, str] | None = None,
            cwd: Path | None = None, exe: str | None = None) -> subprocess.CompletedProcess:
        command = [exe or args[0], *args[1:]] if exe else args
        return subprocess.run(command, cwd=str(cwd or self.cwd), env=self.env(path=path, extra=extra),
                              capture_output=True, text=True, timeout=180)

    def files(self) -> set[str]:
        return {p.relative_to(self.root).as_posix() for p in self.root.rglob("*") if p.is_file() or p.is_symlink()}


def live_pane_writes(calls: list[str]) -> list[str]:
    """Recorded sentinel calls that are not a Herdr read: any tmux call, or a verb other than list/get."""
    return [line for line in calls
            if not (line.startswith("herdr ") and len(line.split()) >= 3 and line.split()[2] in ("list", "get"))]


def _venv_exe(name: str) -> str:
    assert _VENV is not None
    return str(_VENV / "bin" / name)


def _site_packages() -> Path:
    """Where the venv's own interpreter says pure-Python packages are installed."""
    global _SITE
    if _SITE is None:
        done = subprocess.run([_venv_exe("python"), "-c", "import sysconfig; print(sysconfig.get_path('purelib'))"],
                              capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"}, check=True)
        _SITE = Path(done.stdout.strip()).resolve()
    return _SITE


def _json(done: subprocess.CompletedProcess) -> dict:
    assert done.returncode == 0, f"rc={done.returncode}\nstdout={done.stdout}\nstderr={done.stderr}"
    return json.loads(done.stdout)


def make_git_repo(home: Home, name: str = "repo") -> Path:
    repo = home.root / name
    repo.mkdir()
    base = [_git_dir(), "/usr/bin", "/bin"]
    for args in (["init", "-q", "-b", "main", "."], ["config", "commit.gpgsign", "false"]):
        subprocess.run(["git", *args], cwd=repo, env=home.env(path=base), check=True, capture_output=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, env=home.env(path=base), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, env=home.env(path=base), check=True, capture_output=True)
    return repo


# --------------------------------------------------------------------------- the wheel itself


class WheelBuildTests(unittest.TestCase):
    def test_pyproject_declares_what_the_gate_packs(self) -> None:
        config = read_pyproject()
        self.assertEqual(config["project"]["name"], "pitloop")
        self.assertEqual(config["project"]["dependencies"], [])
        self.assertEqual(set(config["project"]["scripts"]), {"pitloop", "ocx2", "ocx"})
        self.assertEqual(config["tool"]["setuptools"]["packages"]["find"]["where"], ["src"])
        self.assertEqual(config["tool"]["setuptools"]["package-data"],
                         {"pitloop": ["harnesses_data/*.toml", "_revision.txt"]})

    def test_wheel_holds_both_packages_data_and_valid_metadata(self) -> None:
        assert _WHEEL is not None
        version = read_pyproject()["project"]["version"]
        self.assertEqual(_WHEEL.name, f"pitloop-{version}-py3-none-any.whl")
        with zipfile.ZipFile(_WHEEL) as archive:
            names = set(archive.namelist())
            dist_info = f"pitloop-{version}.dist-info"
            for required in ("pitloop/__init__.py", "pitloop/cli.py", "pitloop/__main__.py", "ocx/__init__.py",
                             "pitloop/outcomes.py", f"{dist_info}/METADATA", f"{dist_info}/WHEEL",
                             f"{dist_info}/entry_points.txt", f"{dist_info}/RECORD"):
                self.assertIn(required, names)
            # The old name ships as one compatibility file and nothing else.
            self.assertEqual({name for name in names if name.startswith("ocx/")}, {"ocx/__init__.py"})
            bundled = {name for name in names if fnmatch.fnmatch(name, "pitloop/harnesses_data/*.toml")}
            self.assertEqual({Path(name).stem for name in bundled}, {"aider", "goose", "ollama", "opencode"})
            self.assertFalse([name for name in names if "__pycache__" in name or name.startswith("tests/")])
            entry_points = archive.read(f"{dist_info}/entry_points.txt").decode()
            for script, target in (("pitloop", "pitloop.cli:main"), ("ocx2", "ocx.cli:main"), ("ocx", "ocx.cli:main")):
                self.assertIn(f"{script} = {target}", entry_points)
            self.assertIn(f"Name: pitloop\nVersion: {version}\n", archive.read(f"{dist_info}/METADATA").decode())
            # RECORD lists every file except itself with its real sha256 and size.
            rows = [line.split(",") for line in archive.read(f"{dist_info}/RECORD").decode().splitlines()]
            self.assertEqual({row[0] for row in rows}, names)
            for path, digest, size in rows:
                if path.endswith("RECORD"):
                    self.assertEqual((digest, size), ("", ""))
                    continue
                data = archive.read(path)
                self.assertEqual(digest, "sha256=" + _b64(hashlib.sha256(data).digest()), path)
                self.assertEqual(int(size), len(data), path)

    def test_builder_refuses_a_package_data_pattern_that_matches_nothing(self) -> None:
        config = read_pyproject()
        broken = {"tool": {"setuptools": {**config["tool"]["setuptools"],
                                          "package-data": {"pitloop": ["harnesses_missing/*.toml"]}}}}
        with self.assertRaisesRegex(AssertionError, "matches no file"):
            collect_wheel_files(broken)

    def test_installed_wheel_has_real_console_scripts_and_dist_info(self) -> None:
        assert _VENV is not None
        version = read_pyproject()["project"]["version"]
        for script in ("pitloop", "ocx", "ocx2"):
            self.assertTrue(os.access(_VENV / "bin" / script, os.X_OK), script)
        self.assertTrue((_site_packages() / f"pitloop-{version}.dist-info" / "RECORD").is_file())
        self.assertTrue((_site_packages() / "pitloop" / "harnesses_data" / "aider.toml").is_file())
        self.assertTrue((_site_packages() / "pitloop" / "cli.py").is_file())


# --------------------------------------------------------------------------- outside the checkout


class InstalledImportTests(unittest.TestCase):
    def test_pitloop_and_ocx_import_from_site_packages_never_the_checkout(self) -> None:
        home = Home(self, "import")
        probe = ("import json, sys, importlib.metadata as m, pitloop, ocx, pitloop.harnesses_data as d;"
                 "print(json.dumps({'pitloop': pitloop.__file__, 'ocx': ocx.__file__, 'data': list(d.__path__),"
                 " 'version': m.version('pitloop'), 'path': sys.path}))")
        done = home.run([_venv_exe("python"), "-c", probe], path=["/usr/bin", "/bin"])
        if done.returncode != 0:  # harnesses_data is data, not a package: fall back to the module probe
            probe = ("import json, sys, importlib.metadata as m, pitloop, ocx;"
                     "print(json.dumps({'pitloop': pitloop.__file__, 'ocx': ocx.__file__,"
                     " 'version': m.version('pitloop'), 'path': sys.path}))")
            done = home.run([_venv_exe("python"), "-c", probe], path=["/usr/bin", "/bin"])
        found = _json(done)
        site = str(_site_packages())
        self.assertTrue(found["pitloop"].startswith(site), found["pitloop"])
        self.assertTrue(found["ocx"].startswith(site), found["ocx"])
        self.assertEqual(found["version"], read_pyproject()["project"]["version"])
        for entry in found["path"]:
            if entry:  # "" is the child's own cwd, which is the temporary home's cwd
                self.assertNotIn(Path(entry).resolve(), (REPO, REPO / "src"), entry)
        self.assertNotIn(str(REPO), json.dumps(found["path"]))
        self.assertEqual(home.cwd.resolve().parent, home.root)
        self.assertFalse(str(home.cwd).startswith(str(REPO)))


class SentinelControlTests(unittest.TestCase):
    def test_the_pane_write_detector_flags_writes_and_allows_reads(self) -> None:
        self.assertEqual(live_pane_writes(["herdr session list", "herdr agent list", "herdr pane get p1"]), [])
        self.assertEqual(live_pane_writes(["herdr pane send p1 hello"]), ["herdr pane send p1 hello"])
        self.assertEqual(live_pane_writes(["herdr pane run p1 ls"]), ["herdr pane run p1 ls"])
        self.assertEqual(live_pane_writes(["tmux send-keys -t 1 x"]), ["tmux send-keys -t 1 x"])
        self.assertEqual(live_pane_writes(["tmux list-panes"]), ["tmux list-panes"])

    def test_a_sentinel_records_a_call_made_through_path(self) -> None:
        home = Home(self, "sentinel")
        home.add_sentinels()
        done = home.run(["herdr", "pane", "send", "p1", "hi"], path=[str(home.sentinels), "/usr/bin", "/bin"])
        self.assertEqual(done.returncode, 1)
        self.assertEqual(live_pane_writes(home.calls.read_text().splitlines()), ["herdr pane send p1 hi"])


class CleanPitloopOnlyTests(unittest.TestCase):
    """The Pitloop-only workflow: only pitloop on PATH, no OCX_* variable, no ocx or ocx2 anywhere."""

    def setUp(self) -> None:
        self.home = Home(self, "clean")
        os.symlink(_venv_exe("pitloop"), self.home.bin / "pitloop")
        self.home.add_sentinels()
        self.path = [str(self.home.bin), str(self.home.sentinels), _git_dir(), "/usr/bin", "/bin"]
        data = self.home.root / ".local" / "share" / "pitloop"
        self.extra = {"PITLOOP_DB_PATH": str(data / "pitloop.db"), "PITLOOP_STATE_PATH": str(data / "state.json"),
                      "PITLOOP_CONFIG_PATH": str(self.home.root / ".config" / "pitloop" / "config.json")}
        self.addCleanup(self.assert_nothing_leaked)

    def assert_nothing_leaked(self) -> None:
        """Negative controls run after every workflow step in this class."""
        files = self.home.files()
        self.assertFalse([f for f in files if f.startswith((".local/share/ocx/", ".config/ocx/", ".cache/ocx/"))], files)
        self.assertFalse((self.home.root / ".local" / "share" / "ocx").exists())
        self.assertFalse((self.home.root / ".config" / "ocx").exists())
        self.assertFalse([f for f in files if "pending" in f.lower() and "ping" in f.lower()], files)
        # status may read Herdr (list/get); a notification is a write verb such as send or run.
        calls = self.home.calls.read_text().splitlines() if self.home.calls.exists() else []
        self.assertEqual(live_pane_writes(calls), [], "a live pane was written to")
        self.assertFalse([f for f in files if f.startswith(("cwd/",))], files)  # nothing written to cwd

    def run_pitloop(self, *args: str, extra: dict | None = None) -> subprocess.CompletedProcess:
        return self.home.run(["pitloop", *args], path=self.path, extra={**self.extra, **(extra or {})})

    def test_00_ocx_and_ocx2_are_absent_and_no_ocx_variable_exists(self) -> None:
        joined = os.pathsep.join(self.path)
        self.assertIsNone(shutil.which("ocx", path=joined))
        self.assertIsNone(shutil.which("ocx2", path=joined))
        self.assertEqual(sorted(p.name for p in self.home.bin.iterdir()), ["pitloop"])
        env = self.home.env(path=self.path, extra=self.extra)
        self.assertEqual([key for key in env if key.startswith("OCX_") or key == "PYTHONPATH"], [])

    def test_version_matches_pyproject_for_script_and_module(self) -> None:
        version = read_pyproject()["project"]["version"]
        script = self.run_pitloop("--version")
        self.assertEqual(script.returncode, 0, script.stderr)
        self.assertTrue(script.stdout.startswith(f"pitloop {version} (installed "), script.stdout)
        module = self.home.run([_venv_exe("python"), "-m", "pitloop", "--version"], path=self.path, extra=self.extra)
        self.assertEqual(module.returncode, 0, module.stderr)
        self.assertEqual(module.stdout, script.stdout)
        self.assertNotIn("deprecated", script.stderr + module.stderr)

    def test_status_and_inbox_status_return_valid_json_with_clean_stderr(self) -> None:
        status = self.run_pitloop("status", "--json")
        payload = _json(status)
        self.assertEqual(payload["tasks"], [])
        inbox = _json(self.run_pitloop("inbox", "status", "--json"))
        self.assertTrue(inbox["ok"])
        self.assertEqual(inbox["outstanding"], 0)
        self.assertNotIn("Traceback", status.stderr)
        self.assertNotIn("deprecated", status.stderr)

    def test_help_lists_each_primary_command_once(self) -> None:
        done = self.run_pitloop("--help")
        self.assertEqual(done.returncode, 0, done.stderr)
        for verb in PRIMARY_VERBS:
            self.assertEqual(done.stdout.count(f"\n    {verb} "), 1, f"{verb} missing or duplicated in help")
            sub = self.run_pitloop(verb, "--help")
            self.assertEqual(sub.returncode, 0, f"{verb}: {sub.stderr}")

    def test_bundled_harness_manifests_are_found_from_the_installed_package(self) -> None:
        payload = _json(self.run_pitloop("harnesses", "--include-bundled", "--json"))
        manifests = {row["name"] for row in payload["harnesses"] if row["source"] == "manifest"}
        self.assertTrue({"aider", "goose", "ollama", "opencode"} <= manifests, manifests)

    def test_cut_commit_verify_uses_pitloop_branches_and_stage_one(self) -> None:
        repo = make_git_repo(self.home)
        cut = _json(self.run_pitloop("cut", "task-one", "--repo", str(repo), "--tier", "1", "--goal", "add b",
                                     "--acceptance", "test -f b.txt", "--allow", "b.txt", "--json"))
        task = cut["task"]
        self.assertEqual(task["branch"], "pitloop/task-one")
        worktree = Path(task["worktree"])
        (worktree / "b.txt").write_text("b\n")
        base = [_git_dir(), "/usr/bin", "/bin"]
        for args in (["add", "b.txt"], ["commit", "-qm", "add b"]):
            subprocess.run(["git", *args], cwd=worktree, env=self.home.env(path=base), check=True, capture_output=True)
        verify = self.run_pitloop("verify", "task-one", "--project", "repo", "--json")
        report = _json(verify)["report"]
        self.assertTrue(report["passed"], report)
        self.assertEqual({check["name"] for check in report["checks"]},
                         {"clean_worktree", "secret_scan", "scope_boundary", "acceptance"})
        self.assertTrue(all(check["passed"] for check in report["checks"]))
        self.assertEqual(report["changed_files"], ["b.txt"])
        self.assertNotIn("deprecated", verify.stderr)
        branch = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=worktree, text=True,
                                env=self.home.env(path=base), capture_output=True).stdout.strip()
        self.assertEqual(branch, "pitloop/task-one")

    def test_init_twice_writes_hooks_once_and_never_the_legacy_ocx_dirs(self) -> None:
        models = str(self.home.root / ".config" / "pitloop" / "models.toml")
        args = ("init", "--apply", "--harnesses", "claude,codex", "--home", str(self.home.root),
                "--models-path", models, "--json")
        first = _json(self.run_pitloop(*args))
        second = _json(self.run_pitloop(*args))
        self.assertTrue(any(action["changed"] for action in first["setup"]["actions"]))
        self.assertFalse(any(action["changed"] for action in second["setup"]["actions"]), second["setup"])
        settings = json.loads((self.home.root / ".claude" / "settings.json").read_text())
        commands = [hook["command"] for entries in settings["hooks"].values() for entry in entries
                    for hook in entry["hooks"]]
        self.assertTrue(commands)
        self.assertEqual(len(commands), len(set(commands)), "duplicate hook command")
        self.assertTrue(all(command.startswith("pitloop hook ") for command in commands), commands)

    def test_state_lands_in_the_pinned_pitloop_directory(self) -> None:
        _json(self.run_pitloop("status", "--json"))
        self.assertTrue((self.home.root / ".local" / "share" / "pitloop" / "pitloop.db").is_file())

    def test_known_limit_without_settings_state_lands_under_home_only(self) -> None:
        # With no PITLOOP_* path and no profile, the engine still defaults to its pre-1.6 data
        # directory under HOME. The gate records that this stays inside HOME; moving the default
        # is the engine transfer scheduled after v1.6.
        other = Home(self, "default-paths")
        os.symlink(_venv_exe("pitloop"), other.bin / "pitloop")
        before = set(os.listdir(REPO))
        done = other.run(["pitloop", "status", "--json"], path=[str(other.bin), "/usr/bin", "/bin"])
        self.assertEqual(_json(done)["tasks"], [])
        self.assertTrue(all(not f.startswith("cwd/") for f in other.files()))
        self.assertEqual(set(os.listdir(REPO)), before)


# --------------------------------------------------------------------------- transition aliases


class TransitionAliasTests(unittest.TestCase):
    def check_alias(self, alias: str) -> None:
        home = Home(self, alias)
        path = [str(Path(_venv_exe(alias)).parent), _git_dir(), "/usr/bin", "/bin"]
        version = read_pyproject()["project"]["version"]
        shown = home.run([alias, "--version"], path=path)
        self.assertEqual(shown.returncode, 0, shown.stderr)
        # Both transition aliases share one parser, which names itself "ocx" in --version.
        self.assertRegex(shown.stdout, rf"^ocx2? {version.replace('.', '[.]')} \(")
        self.assertIn(f"warning: '{alias}' is deprecated and will be removed in v1.7", shown.stderr)
        status = home.run([alias, "status", "--json"], path=path)
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertEqual(json.loads(status.stdout)["tasks"], [])  # stdout stays pure JSON
        self.assertIn(f"warning: '{alias}' is deprecated", status.stderr)
        self.assertNotIn("deprecated", status.stdout)
        self.assertNotIn("Traceback", status.stderr)
        # An alias run forwards to the one Pitloop engine: the same ledger answers both.
        again = home.run(["pitloop", "status", "--json"], path=path)
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)["tasks"], [])
        self.assertNotIn("deprecated", again.stderr)

    def test_ocx_forwards_with_a_deprecation_warning_and_clean_json(self) -> None:
        self.check_alias("ocx")

    def test_ocx2_forwards_with_a_deprecation_warning_and_clean_json(self) -> None:
        self.check_alias("ocx2")

    def test_each_alias_counts_only_itself(self) -> None:
        home = Home(self, "alias-count")
        path = [str(Path(_venv_exe("ocx")).parent), "/usr/bin", "/bin"]
        self.assertEqual(home.run(["ocx", "status", "--json"], path=path).returncode, 0)
        usage = home.root / ".local" / "share" / "ocx" / "alias-usage.json"
        counts = json.loads(usage.read_text())["counts"]
        self.assertTrue(all(key.startswith("ocx:") for key in counts), counts)


# --------------------------------------------------------------------------- upgraded legacy home


class UpgradedHomeTests(unittest.TestCase):
    def test_legacy_home_previews_read_only_migrates_and_reads_back_without_aliases(self) -> None:
        home = Home(self, "upgrade")
        repo = make_git_repo(home)
        alias_path = [str(Path(_venv_exe("ocx")).parent), _git_dir(), "/usr/bin", "/bin"]
        # Seed a synthetic legacy home with the installed legacy alias: a real task row and a config.
        cut = home.run(["ocx", "cut", "legacy-task", "--repo", str(repo), "--tier", "1", "--goal", "legacy",
                        "--acceptance", "true", "--json"], path=alias_path)
        self.assertEqual(cut.returncode, 0, cut.stderr)
        config_dir = home.root / ".config" / "ocx"
        config_dir.mkdir(parents=True)
        (config_dir / "config.json").write_text("{}\n")
        legacy_db = home.root / ".local" / "share" / "ocx" / "ocx.db"
        self.assertTrue(legacy_db.is_file())

        os.symlink(_venv_exe("pitloop"), home.bin / "pitloop")
        clean_path = [str(home.bin), _git_dir(), "/usr/bin", "/bin"]
        self.assertIsNone(shutil.which("ocx", path=os.pathsep.join(clean_path)))
        self.assertIsNone(shutil.which("ocx2", path=os.pathsep.join(clean_path)))

        # Preview writes nothing: not one file appears, changes or disappears.
        def snapshot() -> dict[str, str]:
            return {name: hashlib.sha256((home.root / name).read_bytes()).hexdigest()
                    for name in sorted(home.files()) if not name.startswith(("repo/", "cwd/")) and (home.root / name).is_file()
                    and not name.endswith(("-wal", "-shm", ".lock"))}

        before = snapshot()
        preview = _json(home.run(["pitloop", "profile", "migrate", "--preview", "--json"], path=clean_path))
        self.assertEqual(preview["mode"], "preview")
        self.assertTrue(preview["read_only"])
        self.assertTrue(preview["ready"], preview["blockers"])
        self.assertEqual(snapshot(), before)
        self.assertFalse((home.root / ".config" / "pitloop").exists())

        applied = _json(home.run(["pitloop", "profile", "migrate", "--apply", "--target-profile", "default", "--json"],
                                 path=clean_path))
        self.assertEqual(applied["status"], "completed", applied)
        self.assertEqual(applied["parity"]["result"], "match")
        self.assertTrue(Path(applied["profile"]["db_path"]).is_file())
        self.assertTrue(Path(applied["sentinel"]).is_file())

        # Pitloop-only read-back: no alias on PATH, no OCX_* variable, the migrated task is visible.
        status = home.run(["pitloop", "status", "--json"], path=clean_path)
        payload = _json(status)
        self.assertEqual([(t["project"], t["task_id"]) for t in payload["tasks"]], [("repo", "legacy-task")])
        self.assertNotIn("deprecated", status.stderr)
        self.assertNotIn("Traceback", status.stderr)
        # The migrated profile ledger, not the retired legacy one, holds the task.
        with sqlite3.connect(f"{Path(applied['profile']['db_path']).as_uri()}?mode=ro", uri=True) as conn:
            rows = conn.execute("SELECT project, task_id, branch FROM tasks").fetchall()
        self.assertEqual(rows, [("repo", "legacy-task", "pitloop/legacy-task")])


if __name__ == "__main__":
    unittest.main()
