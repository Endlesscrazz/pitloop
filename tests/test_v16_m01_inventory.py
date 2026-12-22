"""v1.6 M01: the OCX/OCX2 public inventory must cover every public surface and fail closed.

`verify_inventory` compares `docs/migrations/v16-ocx-inventory.md` with `pyproject.toml`, the CLI
parser, the source tree, and the launcher files. A surface that the inventory does not map is a
finding that names its owner and path, and `assert_inventory_complete` raises until it is mapped.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from ocx import cli

REPO = Path(__file__).resolve().parents[1]
DOC_REL = Path("docs/migrations/v16-ocx-inventory.md")
REQUIRED_COLUMNS = ("Item", "ocx (v1)", "ocx2 (v2)", "Pitloop replacement / v1.7 plan", "Owner", "Verification")
LAUNCHER_DIRS = ("scripts", "packaging", "examples")
HOME_PATH = re.compile(r'Path\.home\(\)\s*((?:/\s*"[^"]+"\s*)+)')
ENV_VAR = re.compile(r"\bOCX_[A-Z0-9_]*[A-Z0-9](?![A-Z0-9_*])")
EXTRA_DATA_PATHS = (".pitloop/handoffs", ".pitloop-ports.env", ".ocx.json", "alias-usage.json")
HOOK_COMMAND = re.compile(r"hook|notify|shunt-guard")
HOOK_SCRIPT = re.compile(r'canonical_dir / "hooks" / "([^"]+)"')
SECRET_PATTERNS = (
    re.compile(r"/Users/"), re.compile(r"/home/[A-Za-z0-9_.-]+"), re.compile(r"[A-Za-z]:\\Users"),
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(r"\b(?:sk|ghp|gho|xox[baprs])-[A-Za-z0-9_-]{10,}"),
)


class InventoryError(AssertionError):
    """The inventory is incomplete or inconsistent; the message lists every finding."""


def _username_identifier_patterns(user: str) -> tuple[re.Pattern[str], ...]:
    """Patterns that match `user` only as part of a structured personal identifier."""
    name = re.escape(user)
    end = r"(?![A-Za-z0-9_.-])"
    return (
        re.compile(rf"/(?:Users|home)/{name}{end}"),                       # absolute home path
        re.compile(rf"[A-Za-z]:[\\/]+Users[\\/]+{name}{end}"),              # Windows profile path
        re.compile(rf"(?<![A-Za-z0-9_])~{name}(?=[/\\\s`'\")]|$)"),         # ~user/ home shorthand
        re.compile(rf"(?<![A-Za-z0-9_.-]){name}@[A-Za-z0-9_.-]+"),          # user@host
        re.compile(rf"(?:\$HOME|\$\{{HOME\}}|%USERPROFILE%|%HOME%)[/\\]+{name}{end}"),  # HOME prefix
    )


# ---- parsing -----------------------------------------------------------------------------------

def _plain(cell: str) -> str:
    return cell.strip().strip("`").strip()


def parse_tables(text: str) -> dict[str, list[dict[str, str]]]:
    """Return `{section heading: [row dict, ...]}` for every markdown table in the text."""
    sections: dict[str, list[dict[str, str]]] = {}
    heading = ""
    header: list[str] | None = None
    for line in text.splitlines():
        if line.startswith("## "):
            heading, header = line[3:].strip(), None
            continue
        if not line.startswith("|"):
            header = None
            continue
        cells = [c.strip() for c in line.strip().strip("|").split(" | ")]
        if header is None:
            header = cells
        elif all(set(c) <= {"-", ":", " "} for c in cells):
            continue
        else:
            sections.setdefault(heading, []).append(dict(zip(header, cells)))
    return sections


def _words(cell: str) -> set[str]:
    return set(re.findall(r"`([^`]+)`", cell))


def _items(rows: list[dict[str, str]]) -> set[str]:
    return {_plain(r.get("Item", "")) for r in rows}


# ---- discovery ---------------------------------------------------------------------------------

def _walk(parser: argparse.ArgumentParser, prefix: str = "") -> tuple[set[str], set[str]]:
    flags: set[str] = set()
    subs: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                subs.add(prefix + name)
                nested_flags, nested_subs = _walk(sub, prefix + name + " ")
                flags |= nested_flags
                subs |= nested_subs
        else:
            flags |= {o for o in action.option_strings if o.startswith("--") and o != "--help"}
    return flags, subs


def discover_commands() -> dict[str, tuple[set[str], set[str]]]:
    top = cli._parser(prog="pitloop")
    action = next(a for a in top._actions if isinstance(a, argparse._SubParsersAction))
    found = {name: _walk(sub) for name, sub in action.choices.items()}
    global_flags = {
        o for a in top._actions if not isinstance(a, argparse._SubParsersAction)
        for o in a.option_strings if o.startswith("--") and o != "--help"
    }
    found["(global)"] = (global_flags, set())
    return found


def _relative_files(root: Path, *dirs: str) -> set[str]:
    found: set[str] = set()
    for name in dirs:
        base = root / name
        if base.is_dir():
            found |= {p.relative_to(root).as_posix() for p in base.rglob("*") if p.is_file() and "__pycache__" not in p.parts}
    return found


def discover_launchers(root: Path) -> set[str]:
    files = _relative_files(root, *LAUNCHER_DIRS)
    files |= {p.name for p in root.glob("Dockerfile*") if p.is_file()}
    return files


def discover_env_vars(root: Path) -> set[str]:
    found: set[str] = set()
    candidates = [p for p in (root / "src").rglob("*.py")]
    candidates += [p for p in root.glob("Dockerfile*") if p.is_file()]
    for name in ("mod", "scripts", "examples", "packaging"):
        base = root / name
        if base.is_dir():
            candidates += [p for p in base.rglob("*") if p.is_file()]
    for path in candidates:
        try:
            found |= set(ENV_VAR.findall(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            continue
    return found


def discover_modules(root: Path) -> set[str]:
    modules: set[str] = set()
    for path in (root / "src").rglob("*.py"):
        parts = list(path.relative_to(root / "src").with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        modules.add(".".join(parts))
    return modules


def discover_home_paths(root: Path) -> set[str]:
    found: set[str] = set()
    for path in (root / "src").rglob("*.py"):
        for match in HOME_PATH.finditer(path.read_text(encoding="utf-8")):
            found.add("~/" + "/".join(re.findall(r'"([^"]+)"', match.group(1))))
    return found


def owner_for(path: str, owner_map: dict[str, str]) -> str:
    matches = [prefix for prefix in owner_map if path.startswith(prefix)]
    return owner_map[max(matches, key=len)] if matches else "UNOWNED"


# ---- verification ------------------------------------------------------------------------------

def verify_inventory(root: Path, doc_text: str) -> list[str]:
    """Return one finding per gap. An empty list means the inventory is complete."""
    findings: list[str] = []
    tables = parse_tables(doc_text)
    owner_rows = tables.get("Owner map", [])
    owner_map = {_plain(r["Path prefix"]): r["Owner"] for r in owner_rows}
    owner_names = set(owner_map.values()) | {"pitloop-harness"}

    def need(section: str) -> list[dict[str, str]]:
        rows = tables.get(section)
        if not rows:
            findings.append(f"missing section: {section}")
            return []
        return rows

    # Row shape: owners, verification, and both alias columns are present for every row.
    for section, rows in tables.items():
        if section == "Owner map":
            continue
        for row in rows:
            item = _plain(row.get("Item", "?"))
            missing = [c for c in REQUIRED_COLUMNS if not row.get(c, "").strip()]
            if missing:
                findings.append(f"{section}: {item} lacks {', '.join(missing)}")
                continue
            if row["Owner"].strip() not in owner_names:
                findings.append(f"{section}: {item} has unknown owner {row['Owner']!r}")
            if not row["Verification"].startswith(("verified:", "planned:")):
                findings.append(f"{section}: {item} verification must start with 'verified:' or 'planned:'")
            test_path = re.search(r"tests/[\w./-]+\.py", row["Verification"])
            if test_path and (root / "tests").is_dir() and not (root / test_path.group(0)).is_file():
                findings.append(f"{section}: {item} cites missing test {test_path.group(0)}")

    # Launchers: console scripts from pyproject.toml.
    launch_rows = need("Launch paths and launchers")
    launch_items = _items(launch_rows)
    pyproject = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    for script in pyproject.get("project", {}).get("scripts", {}):
        if f"pyproject.toml:{script}" not in launch_items:
            findings.append(f"unmapped launcher pyproject.toml:{script} (owner: {owner_for('pyproject.toml', owner_map)})")
    # Launchers: every file launcher and Dockerfile.
    for path in sorted(discover_launchers(root)):
        if path not in launch_items:
            findings.append(f"unmapped launcher {path} (owner: {owner_for(path, owner_map)})")
    # Rows that name a repository file must point at a file that exists.
    for item in sorted(launch_items):
        if re.match(r"(scripts|packaging|examples|mod)/|Dockerfile", item) and not (root / item).is_file():
            findings.append(f"stale launcher row {item}: file does not exist")

    # Commands and flags.
    commands = discover_commands()
    command_items = _items(need("Commands"))
    for name in sorted(set(commands) - {"(global)"} - command_items):
        findings.append(f"unmapped command {name} (owner: {owner_for('src/pitloop/cli.py', owner_map)})")
    for name in sorted(command_items - set(commands)):
        findings.append(f"stale command row {name}")
    flag_rows = {_plain(r["Item"]): r for r in need("Flags") if "Item" in r}
    for name, (flags, subs) in sorted(commands.items()):
        row = flag_rows.get(name)
        if row is None:
            findings.append(f"unmapped flags row for {name} (owner: {owner_for('src/pitloop/cli.py', owner_map)})")
            continue
        for label, expected, cell in (("flags", flags, row.get("Flags", "")), ("subcommands", subs, row.get("Subcommands", ""))):
            documented = _words(cell)
            if documented != expected:
                findings.append(
                    f"{name} {label} differ: undocumented={sorted(expected - documented)} stale={sorted(documented - expected)}"
                )

    # Environment variables.
    documented_env = _items(need("Environment variables"))
    discovered_env = discover_env_vars(root)
    for var in sorted(discovered_env - documented_env):
        findings.append(f"unmapped env var {var} (owner: {owner_for('src/pitloop/', owner_map)})")
    for var in sorted(documented_env - discovered_env):
        findings.append(f"stale env var row {var}")

    # Python imports.
    documented_imports = _items(need("Python imports"))
    discovered_modules = discover_modules(root)
    for module in sorted(discovered_modules - documented_imports):
        findings.append(f"unmapped import {module} (owner: {owner_for('src/' + module.replace('.', '/'), owner_map)})")
    for module in sorted(documented_imports - discovered_modules):
        findings.append(f"stale import row {module}")

    # Data paths.
    documented_paths = _items(need("Data paths"))
    for path in sorted((discover_home_paths(root) | set(EXTRA_DATA_PATHS)) - documented_paths):
        findings.append(f"unmapped data path {path} (owner: {owner_for('src/pitloop/', owner_map)})")

    # Hooks.
    hook_items = _items(need("Hooks"))
    needed_hooks = {c for c in commands if HOOK_COMMAND.search(c)}
    needed_hooks |= set(HOOK_SCRIPT.findall((root / "src/pitloop/harness_sync.py").read_text(encoding="utf-8")))
    needed_hooks |= {p for p in _relative_files(root, "mod") if p.endswith("hooks.json")}
    for hook in sorted(needed_hooks - hook_items):
        findings.append(f"unmapped hook {hook} (owner: {owner_for('src/pitloop/', owner_map)})")

    # Plugin, installers, and bundled templates.
    plugin_items = _items(need("Plugin"))
    for path in sorted(_relative_files(root, "mod") - plugin_items):
        findings.append(f"unmapped plugin file {path} (owner: {owner_for(path, owner_map)})")
    installer_items = _items(need("Installers and templates"))
    for path in sorted(p for p in _relative_files(root, "src/pitloop/harnesses_data") if p.endswith(".toml")):
        if path not in installer_items:
            findings.append(f"unmapped template {path} (owner: {owner_for(path, owner_map)})")
    if not any(i.startswith("packaging/") for i in installer_items):
        findings.append("installers section does not list the packaging files")
    if not _items(need("Integrations")):
        findings.append("integrations section is empty")

    # Privacy: nothing machine-specific may appear in the file.
    # Full home paths are matched as exact substrings. The bare user name is matched only inside
    # structured identifiers, so ordinary prose (for example "test runner" under the CI account
    # `runner`) is not a false positive.
    home_values = {str(Path.home()), os.path.expanduser("~")}
    for value in sorted(v for v in home_values if v and len(v) > 2):
        if value in doc_text:
            findings.append("inventory contains a machine-specific value (user name or home directory)")
    user = getpass.getuser()
    if user and len(user) > 2 and any(p.search(doc_text) for p in _username_identifier_patterns(user)):
        findings.append("inventory contains a machine-specific value (user name or home directory)")
    for pattern in SECRET_PATTERNS:
        for match in pattern.finditer(doc_text):
            findings.append(f"inventory contains a private-looking value matching {pattern.pattern!r}: {match.group(0)[:12]}...")
    return findings


def assert_inventory_complete(root: Path, doc_text: str) -> None:
    findings = verify_inventory(root, doc_text)
    if findings:
        raise InventoryError("OCX inventory is incomplete:\n- " + "\n- ".join(findings))


# ---- tests -------------------------------------------------------------------------------------

class InventoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.doc_text = (REPO / DOC_REL).read_text(encoding="utf-8")

    def test_inventory_covers_every_public_surface(self) -> None:
        assert_inventory_complete(REPO, self.doc_text)

    def test_both_console_scripts_are_mapped_separately(self) -> None:
        scripts = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))["project"]["scripts"]
        self.assertTrue({"pitloop", "ocx", "ocx2"} <= set(scripts))
        rows = {_plain(r["Item"]): r for r in parse_tables(self.doc_text)["Launch paths and launchers"]}
        self.assertIn("forwarding alias", rows["pyproject.toml:ocx"]["Pitloop replacement / v1.7 plan"])
        self.assertIn("forwarding alias", rows["pyproject.toml:ocx2"]["Pitloop replacement / v1.7 plan"])
        self.assertIn("console script `ocx`", rows["pyproject.toml:ocx"]["ocx (v1)"])
        self.assertIn("console script `ocx2`", rows["pyproject.toml:ocx2"]["ocx2 (v2)"])

    def test_inventory_has_no_private_machine_details(self) -> None:
        findings = [f for f in verify_inventory(REPO, self.doc_text) if "private" in f or "machine-specific" in f]
        self.assertEqual(findings, [])

    def test_privacy_check_catches_a_seeded_leak(self) -> None:
        leaked = self.doc_text + f"\nSee {Path.home()}/notes and /Users/someone/x and key sk-abcdefghijklmnop12.\n"
        findings = verify_inventory(REPO, leaked)
        self.assertTrue(any("machine-specific" in f for f in findings), findings)
        self.assertTrue(any("private-looking" in f for f in findings), findings)

    def test_ci_runner_account_does_not_false_positive_on_prose(self) -> None:
        """Under the CI account `runner`, "Parallel test runner" prose passes; personal paths still fail."""
        self.assertIn("runner", self.doc_text)  # the prose that triggered the CI false positive
        with mock.patch.object(getpass, "getuser", return_value="runner"), \
                mock.patch.object(Path, "home", return_value=Path("/home/runner")), \
                mock.patch.dict(os.environ, {"HOME": "/home/runner"}):
            self.assertEqual(verify_inventory(REPO, self.doc_text), [])
            assert_inventory_complete(REPO, self.doc_text)
            seeded = (
                "/home/runner/.config/pitloop",
                "/Users/runner/notes",
                "C:\\Users\\runner\\x",
                "~runner/.pitloop",
                "runner@buildhost",
                "$HOME/runner/data",
            )
            for leak in seeded:
                with self.subTest(leak=leak):
                    findings = verify_inventory(REPO, self.doc_text + f"\nSee {leak} here.\n")
                    self.assertTrue(any("machine-specific" in f or "private-looking" in f for f in findings), findings)
            # User-name identifiers alone (no other pattern covers them) must be caught by the user check.
            for leak in ("~runner/.pitloop", "runner@buildhost", "$HOME/runner/data"):
                with self.subTest(user_only=leak):
                    findings = verify_inventory(REPO, self.doc_text + f"\nSee {leak} here.\n")
                    self.assertTrue(any("machine-specific" in f for f in findings), findings)

    def test_every_row_is_a_complete_mapping(self) -> None:
        for section, rows in parse_tables(self.doc_text).items():
            if section == "Owner map":
                continue
            for row in rows:
                for column in REQUIRED_COLUMNS:
                    self.assertTrue(row[column].strip(), f"{section}: {row['Item']} lacks {column}")

    def test_incomplete_rows_are_findings(self) -> None:
        broken = self.doc_text.replace("| pitloop-core | verified: tests/test_v16_m01_inventory.py (parser parity) |", "| nobody | |", 1)
        self.assertNotEqual(broken, self.doc_text)
        findings = verify_inventory(REPO, broken)
        self.assertTrue(any("unknown owner" in f or "lacks" in f for f in findings), findings)


class UnmappedLauncherNegativeControlTests(unittest.TestCase):
    """M01 negative control: a seeded legacy-only launcher fails closed until it is mapped."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="pitloop-m01-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        shutil.copy2(REPO / "pyproject.toml", self.root / "pyproject.toml")
        for name in ("scripts", "packaging", "examples", "mod"):
            shutil.copytree(REPO / name, self.root / name)
        shutil.copy2(REPO / "Dockerfile.worker", self.root / "Dockerfile.worker")
        for name in ("src", "tests"):
            os.symlink(REPO / name, self.root / name)
        self.doc_text = (REPO / DOC_REL).read_text(encoding="utf-8")

    def test_baseline_copy_is_complete(self) -> None:
        assert_inventory_complete(self.root, self.doc_text)

    def test_unmapped_legacy_launcher_names_owner_and_path_and_fails_closed(self) -> None:
        launcher = self.root / "scripts" / "ocx-legacy-launch"
        launcher.write_text("#!/bin/sh\nexec ocx2 run \"$@\"\n", encoding="utf-8")
        launcher.chmod(0o755)
        with self.assertRaises(InventoryError) as caught:
            assert_inventory_complete(self.root, self.doc_text)
        message = str(caught.exception)
        self.assertIn("unmapped launcher scripts/ocx-legacy-launch (owner: pitloop-release)", message)
        # Fails closed again on every later check until a row maps the launcher.
        self.assertEqual(len(verify_inventory(self.root, self.doc_text)), 1)
        mapped = self.doc_text.replace(
            "| `scripts/test_parallel.py` |",
            "| `scripts/ocx-legacy-launch` | `ocx2 run` wrapper | `ocx2 run` wrapper | Replace with `pitloop run`. v1.7: delete. "
            "| pitloop-release | planned: replace the wrapper | Seeded launcher. |\n| `scripts/test_parallel.py` |",
            1,
        )
        self.assertNotEqual(mapped, self.doc_text)
        self.assertEqual(verify_inventory(self.root, mapped), [])

    def test_unmapped_console_script_is_a_finding(self) -> None:
        pyproject = self.root / "pyproject.toml"
        pyproject.write_text(
            pyproject.read_text(encoding="utf-8").replace(
                'ocx = "ocx.cli:main"', 'ocx = "ocx.cli:main"\nocxlegacy = "ocx.cli:main"', 1),
            encoding="utf-8",
        )
        findings = verify_inventory(self.root, self.doc_text)
        self.assertEqual(findings, ["unmapped launcher pyproject.toml:ocxlegacy (owner: pitloop-release)"])

    def test_unmapped_plugin_file_names_its_owner(self) -> None:
        (self.root / "mod" / "ocx-mod" / "hooks" / "extra.ts").write_text("export {}\n", encoding="utf-8")
        findings = verify_inventory(self.root, self.doc_text)
        self.assertEqual(findings, ["unmapped plugin file mod/ocx-mod/hooks/extra.ts (owner: pitloop-plugin)"])

    def test_launcher_outside_every_owned_prefix_reports_unowned(self) -> None:
        self.assertEqual(owner_for("tools/ocx-launch", {"scripts/": "pitloop-release"}), "UNOWNED")


if __name__ == "__main__":
    unittest.main()
