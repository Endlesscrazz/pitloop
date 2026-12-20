"""Day-1 Clean-Home independence and the standing coupling guard.

Two parts:

- An end-to-end Day-1 flow runs the real CLI in an empty temporary home: no canonical agents
  directory, no herdr on PATH, and no personal config or workflow.toml. Each step must succeed
  with only the neutral core defaults.
- A coupling guard scans src/ and mod/ for private terms. Public CI runs the synthetic denylist
  self-test only; it holds no private terms. Local pre-landing runs supply
  PITLOOP_COUPLING_DENYLIST_FILE (one term per line, # for comments, and "exempt: <path>" lines
  for repo-relative files the scan skips, such as an author attribution) and record the guard's
  output in lane reports.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src"
SCAN_ROOTS = ("src", "mod")
DENYLIST_ENV = "PITLOOP_COUPLING_DENYLIST_FILE"
SKIP_DIRS = {"__pycache__", "node_modules", ".git", ".mypy_cache", ".pytest_cache", ".ruff_cache"}
MAX_SCAN_BYTES = 2_000_000

# Strings that only a personal or legacy default would print in a fresh home.
PERSONAL_DEFAULT_MARKERS = ("master-planner", "Master Planner", "ARCHITECTURE-NORTH-STAR", "projects/Clones")


EXEMPT_PREFIX = "exempt:"


def read_denylist(path: Path) -> tuple[list[str], frozenset[str]]:
    """Return (lowercased terms, exempt repo-relative paths), skipping blank lines and # comments."""
    terms: list[str] = []
    exempt: set[str] = set()
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith(EXEMPT_PREFIX):
            exempt.add(line[len(EXEMPT_PREFIX):].strip().strip("/"))
        else:
            terms.append(line.lower())
    return terms, frozenset(exempt)


def scan_for_terms(base: Path, roots: tuple[str, ...], terms: list[str],
                   exempt: frozenset[str] = frozenset()) -> tuple[int, list[str]]:
    """Scan text files under base/<root> for any term (case-insensitive), skipping exempt files.

    Returns (files scanned, hits). A hit reads "relative/path:line: term" and never echoes the line.
    """
    scanned = 0
    hits: list[str] = []
    for root_name in roots:
        top = base / root_name
        if not top.is_dir():
            continue
        for current, dirs, files in os.walk(top):
            dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS and not d.endswith(".egg-info"))
            for name in sorted(files):
                path = Path(current) / name
                if path.relative_to(base).as_posix() in exempt:
                    continue
                try:
                    if path.stat().st_size > MAX_SCAN_BYTES:
                        continue
                    data = path.read_bytes()
                except OSError:
                    continue
                if b"\0" in data[:4096]:
                    continue
                scanned += 1
                text = data.decode("utf-8", errors="replace").lower()
                for term in terms:
                    if term not in text:
                        continue
                    for number, line in enumerate(text.splitlines(), 1):
                        if term in line:
                            hits.append(f"{path.relative_to(base).as_posix()}:{number}: {term}")
    return scanned, hits


def run_coupling_guard(base: Path, denylist: Path) -> tuple[int, int, list[str]]:
    terms, exempt = read_denylist(denylist)
    scanned, hits = scan_for_terms(base, SCAN_ROOTS, terms, exempt)
    return len(terms), scanned, hits


class CouplingGuardSelfTest(unittest.TestCase):
    """Always on: proves the guard fails on a forbidden term and passes on a clean tree."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.denylist = self.base / "denylist.txt"
        self.denylist.write_text("# synthetic terms only\n\nZebra-Orchard\n  quillfeather  \n", encoding="utf-8")
        (self.base / "src" / "pkg").mkdir(parents=True)
        (self.base / "mod" / "hooks").mkdir(parents=True)
        (self.base / "src" / "pkg" / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.base / "mod" / "hooks" / "hook.ts").write_text("export const x = 1;\n", encoding="utf-8")

    def test_denylist_reader_skips_comments_and_blank_lines(self):
        self.assertEqual(read_denylist(self.denylist), (["zebra-orchard", "quillfeather"], frozenset()))

    def test_clean_tree_passes(self):
        count, scanned, hits = run_coupling_guard(self.base, self.denylist)
        self.assertEqual((count, scanned, hits), (2, 2, []))

    def test_forbidden_term_in_src_fails(self):
        (self.base / "src" / "pkg" / "core.py").write_text("OWNER = 'ZEBRA-orchard'\n", encoding="utf-8")
        _, _, hits = run_coupling_guard(self.base, self.denylist)
        self.assertEqual(hits, ["src/pkg/core.py:1: zebra-orchard"])

    def test_forbidden_term_in_mod_fails(self):
        (self.base / "mod" / "hooks" / "hook.ts").write_text("// a\n// QuillFeather\n", encoding="utf-8")
        _, _, hits = run_coupling_guard(self.base, self.denylist)
        self.assertEqual(hits, ["mod/hooks/hook.ts:2: quillfeather"])

    def test_exempt_path_is_skipped_and_others_still_fail(self):
        (self.base / "mod" / "hooks" / "about.json").write_text('{"author": "Zebra-Orchard"}\n', encoding="utf-8")
        (self.base / "src" / "pkg" / "core.py").write_text("# zebra-orchard\n", encoding="utf-8")
        with self.denylist.open("a", encoding="utf-8") as stream:
            stream.write("exempt: mod/hooks/about.json\n")
        self.assertEqual(read_denylist(self.denylist)[1], frozenset({"mod/hooks/about.json"}))
        _, _, hits = run_coupling_guard(self.base, self.denylist)
        self.assertEqual(hits, ["src/pkg/core.py:1: zebra-orchard"])

    def test_paths_outside_scan_roots_and_caches_are_ignored(self):
        (self.base / "docs").mkdir()
        (self.base / "docs" / "note.md").write_text("zebra-orchard\n", encoding="utf-8")
        cache = self.base / "src" / "pkg" / "__pycache__"
        cache.mkdir()
        (cache / "core.txt").write_text("zebra-orchard\n", encoding="utf-8")
        _, _, hits = run_coupling_guard(self.base, self.denylist)
        self.assertEqual(hits, [])


class CouplingGuardLocal(unittest.TestCase):
    """Runs only when a local denylist is supplied; prints a summary line for the lane report."""

    def test_src_and_mod_hold_no_denylisted_terms(self):
        configured = os.environ.get(DENYLIST_ENV, "").strip()
        if not configured:
            # Public CI: prove the real scan roots are walked, using a term that matches nothing.
            sentinel = "synthetic-" + "sentinel-" + "q7zx"
            scanned, hits = scan_for_terms(ROOT, SCAN_ROOTS, [sentinel])
            print(f"coupling guard: {DENYLIST_ENV} is not set, so public CI runs the synthetic self-test only; "
                  f"{scanned} file(s) under src/ and mod/ scanned against a synthetic sentinel", file=sys.stderr)
            self.assertGreater(scanned, 0)
            self.assertEqual(hits, [])
            return
        denylist = Path(configured).expanduser()
        self.assertTrue(denylist.is_file(), f"{DENYLIST_ENV} does not name a readable file")
        count, scanned, hits = run_coupling_guard(ROOT, denylist)
        print(f"coupling guard: {count} term(s), {scanned} file(s) under src/ and mod/, {len(hits)} hit(s)",
              file=sys.stderr)
        self.assertGreater(count, 0, "the denylist file holds no terms")
        self.assertEqual(hits, [])


class DayOneCleanHomeTests(unittest.TestCase):
    """The core workflow runs in an empty home with only neutral defaults."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        git = shutil.which("git")
        self.assertIsNotNone(git, "git must be installed")
        (self.bin / "git").symlink_to(git)
        (self.bin / "python3").symlink_to(sys.executable)
        path_dirs = [str(self.bin)] + [d for d in ("/usr/bin", "/bin") if not Path(d, "herdr").exists()]
        self.path = os.pathsep.join(path_dirs)
        self.env = {
            "HOME": str(self.home),
            "PATH": self.path,
            "PYTHONPATH": str(SOURCE),
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": str(self.root),
            "LANG": "C.UTF-8",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.invalid",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.invalid",
        }
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        self.outputs: list[str] = []

    def git(self, cwd: Path, *args: str) -> str:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                                env=self.env, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def cli(self, *argv: str, cwd: Path | None = None, stdin: str | None = None,
            expect: int | None = 0) -> subprocess.CompletedProcess[str]:
        command = [sys.executable, "-c", "import sys; from ocx.cli import main; sys.exit(main())",
                   "--db", str(self.db), "--state-out", str(self.state), *argv]
        if argv[:1] == ("rollover",):
            command = command[:3] + list(argv)
        result = subprocess.run(command, capture_output=True, text=True, env=self.env,
                                cwd=str(cwd or self.root), input=stdin, timeout=180)
        self.outputs.append(result.stdout + result.stderr)
        if expect is not None:
            self.assertEqual(result.returncode, expect, f"{argv}: {result.stdout}\n{result.stderr}")
        return result

    def test_day_one_flow_in_an_empty_home(self):
        self.assertIsNone(shutil.which("herdr", path=self.path))
        self.assertEqual(list(self.home.iterdir()), [])
        repo = self.root / "repo"
        repo.mkdir()
        self.git(repo, "init", "-b", "main")
        (repo / "README.md").write_text("demo\n", encoding="utf-8")
        self.git(repo, "add", "README.md")
        self.git(repo, "commit", "-m", "init")

        init = self.cli("config", "--init", "--json")
        config_files = sorted(p for p in self.home.rglob("config.json"))
        self.assertEqual(len(config_files), 1, init.stdout)
        self.assertFalse((config_files[0].parent / "workflow.toml").exists())

        doctor = json.loads(self.cli("doctor", "--headless", "--json").stdout)
        self.assertTrue(doctor["headless_ready"], doctor)
        canonical = [c for c in doctor["checks"] if c["harness"] == "canonical"]
        self.assertEqual(len(canonical), 1)
        self.assertTrue(canonical[0]["passed"])
        self.assertIn("opt-in", canonical[0]["detail"])

        matches = json.loads(self.cli("skill-match", "--task", "write unit tests", "--cwd", str(repo),
                                      "--json").stdout)
        self.assertEqual(matches["matches"], [])

        cut = json.loads(self.cli("cut", "day-one", "--repo", str(repo), "--goal", "add a file",
                                  "--acceptance", "python3 -c 'pass'", "--json").stdout)
        worktree = Path(cut["task"]["worktree"])
        branch = cut["task"]["branch"]
        (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
        self.git(worktree, "add", "feature.txt")
        self.git(worktree, "commit", "-m", "add feature file")

        verify = self.cli("verify", "day-one", "--json")
        self.assertTrue(json.loads(verify.stdout)["report"]["passed"], verify.stdout)

        self.git(repo, "merge", "--no-ff", branch, "-m", "merge day-one")
        self.cli("clean", "day-one", "--json")
        self.assertFalse(worktree.exists())

        for harness in ("claude", "codex", "agy"):
            self.cli("rollover", "handle", "--harness", harness, "--event", "stop",
                     stdin=json.dumps({"session_id": f"s-{harness}", "cwd": str(repo)}))

        self.assertFalse((self.home / ".agents").exists())
        self.assertEqual(sorted(p.name for p in self.home.rglob("workflow.toml")), [])
        combined = "\n".join(self.outputs)
        for marker in PERSONAL_DEFAULT_MARKERS:
            self.assertNotIn(marker, combined)


class NeutralDocstringTests(unittest.TestCase):
    def test_pane_lookup_example_is_synthetic(self):
        from ocx.herdr import resolve_session_for_pane

        self.assertIn("'ws1:p1' -> 'demo-session'", resolve_session_for_pane.__doc__ or "")


if __name__ == "__main__":
    unittest.main()
