"""End-to-end tests for release and distribution automation."""

from __future__ import annotations

import hashlib
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "release.yml"
SCRIPT = ROOT / "scripts" / "render_homebrew_formula.py"
FORMULA = ROOT / "packaging" / "homebrew" / "pitloop.rb"
SHA = hashlib.sha256(b"pitloop").hexdigest()


def render(out: Path, *extra: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--output", str(out), *extra],
        capture_output=True, text=True,
    )


class ReleaseWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text = WORKFLOW.read_text(encoding="utf-8")

    def test_triggers_on_version_tags(self):
        self.assertIn('tags: ["v*"]', self.text)

    def test_oidc_trusted_publishing_without_tokens(self):
        self.assertIn("id-token: write", self.text)
        self.assertIn("pypa/gh-action-pypi-publish", self.text)
        self.assertNotIn("PYPI_API_TOKEN", self.text)
        self.assertNotIn("password:", self.text)

    def test_gates_and_steps(self):
        for needle in (
            "tomllib", "unittest discover", "node --test mod/ocx-mod",
            "uv build", "gh release create", "dist/*",
            "HOMEBREW_TAP_TOKEN", "Endlesscrazz/homebrew-tap",
            "render_homebrew_formula.py",
        ):
            self.assertIn(needle, self.text)

    def test_publish_depends_on_tests_and_build(self):
        self.assertLess(self.text.index("  test:"), self.text.index("  build:"))
        self.assertIn("needs: test", self.text)
        self.assertIn("needs: build", self.text)

    def test_version_matches_pyproject(self):
        with open(ROOT / "pyproject.toml", "rb") as fh:
            version = tomllib.load(fh)["project"]["version"]
        self.assertRegex(version, r"^\d+\.\d+")


class FormulaRenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_template_properties(self):
        text = FORMULA.read_text(encoding="utf-8")
        self.assertIn('depends_on "python@3.12"', text)
        self.assertIn("pitloop --help", text)
        self.assertNotIn("resource ", text)

    def test_render_substitutes_version_and_checksum(self):
        out = self.tmp / "pitloop.rb"
        res = render(out, "--version", "9.8.7", "--sha256", SHA)
        self.assertEqual(res.returncode, 0, res.stderr)
        text = out.read_text(encoding="utf-8")
        self.assertIn("/refs/tags/v9.8.7.tar.gz", text)
        self.assertIn(f'sha256 "{SHA}"', text)

    def test_explicit_url_and_idempotent(self):
        a, b = self.tmp / "a.rb", self.tmp / "b.rb"
        args = ("--version", "2.0.0", "--url", "https://example.com/x.tar.gz", "--sha256", SHA)
        self.assertEqual(render(a, *args).returncode, 0)
        self.assertEqual(render(b, "--template", str(a), *args).returncode, 0)
        self.assertEqual(a.read_text(), b.read_text())
        self.assertIn('url "https://example.com/x.tar.gz"', a.read_text())

    def test_rejects_bad_sha(self):
        res = render(self.tmp / "o.rb", "--version", "1.0.0", "--sha256", "nothex")
        self.assertNotEqual(res.returncode, 0)
        self.assertFalse((self.tmp / "o.rb").exists())


class BuildTests(unittest.TestCase):
    def test_uv_build_produces_wheel_and_sdist(self):
        self.assertIsNotNone(shutil.which("uv"), "uv is required to run this test")
        out = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, out, True)
        res = subprocess.run(
            ["uv", "build", "--out-dir", str(out)],
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        wheels = list(out.glob("pitloop-*.whl"))
        self.assertEqual(len(wheels), 1)
        self.assertEqual(len(list(out.glob("pitloop-*.tar.gz"))), 1)
        with zipfile.ZipFile(wheels[0]) as zf:
            self.assertTrue(any(n.startswith("pitloop/") for n in zf.namelist()))


if __name__ == "__main__":
    unittest.main()
