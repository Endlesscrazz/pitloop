"""End-to-end tests for release and distribution automation."""

from __future__ import annotations

import hashlib
import json
import os
import re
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

    def jobs(self):
        body = self.text.split("\njobs:\n", 1)[1]
        parts = re.split(r"^  ([\w-]+):\n", body, flags=re.M)
        return {parts[i]: parts[i + 1] for i in range(1, len(parts), 2)}

    def test_job_needs_chain(self):
        jobs = self.jobs()
        self.assertEqual(
            set(jobs), {"test", "build", "publish-pypi", "github-release", "update-homebrew-tap"}
        )
        self.assertNotIn("needs:", jobs["test"])
        for job, dep in (
            ("build", "test"), ("publish-pypi", "build"),
            ("github-release", "publish-pypi"), ("update-homebrew-tap", "github-release"),
        ):
            self.assertRegex(jobs[job], rf"(?m)^    needs: {dep}$")

    def test_job_permissions_are_least_privilege(self):
        jobs = self.jobs()
        self.assertIn("id-token: write", jobs["publish-pypi"])
        self.assertNotIn("contents: write", jobs["publish-pypi"])
        self.assertIn("contents: write", jobs["github-release"])
        self.assertNotIn("id-token", jobs["github-release"])
        for name in ("test", "build", "update-homebrew-tap"):
            self.assertNotIn("id-token", jobs[name])
            self.assertNotIn("contents: write", jobs[name])
        self.assertRegex(self.text.split("\njobs:", 1)[0], r"(?m)^permissions:\n  contents: read$")

    def test_test_job_installs_uv_for_build_tests(self):
        self.assertIn("astral-sh/setup-uv@v5", self.jobs()["test"])

    def run_tag_gate(self, tag, version="1.2.3"):
        script = re.search(r"python3 - <<'PY'\n(.*?)\n\s*PY\n", self.text, re.S).group(1)
        script = "\n".join(line[10:] if line.startswith(" " * 10) else line for line in script.split("\n"))
        work = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, work, True)
        (work / "pyproject.toml").write_text(f'[project]\nname = "x"\nversion = "{version}"\n')
        env = {**os.environ, "GITHUB_REF_NAME": tag}
        return subprocess.run(
            [sys.executable, "-c", script], cwd=work, env=env, capture_output=True, text=True
        )

    def test_tag_gate_accepts_matching_tag(self):
        res = self.run_tag_gate("v1.2.3")
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_tag_gate_rejects_mismatching_tag(self):
        res = self.run_tag_gate("v1.2.4")
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("does not match", res.stderr)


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
        self.assertIn('version "9.8.7"', text)

    def test_versionless_custom_url_keeps_explicit_version_idempotently(self):
        a, b = self.tmp / "a.rb", self.tmp / "b.rb"
        args = ("--version", "3.1.4", "--url", "https://example.com/download", "--sha256", SHA)
        self.assertEqual(render(a, *args).returncode, 0)
        self.assertEqual(render(b, "--template", str(a), *args).returncode, 0)
        self.assertEqual(a.read_text(), b.read_text())
        self.assertEqual(a.read_text().count('version "3.1.4"'), 1)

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
        env = os.environ.copy()
        env.setdefault("UV_CACHE_DIR", str(out / "cache"))
        res = subprocess.run(
            ["uv", "build", "--out-dir", str(out)], env=env,
            cwd=ROOT, capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        wheels = list(out.glob("pitloop-*.whl"))
        self.assertEqual(len(wheels), 1)
        self.assertEqual(len(list(out.glob("pitloop-*.tar.gz"))), 1)
        with zipfile.ZipFile(wheels[0]) as zf:
            self.assertTrue(any(n.startswith("pitloop/") for n in zf.namelist()))
            installed = out / "installed"
            zf.extractall(installed)
        # An unstamped archive still carries its own installation identity.
        version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
        record, = installed.glob("*.dist-info/RECORD")
        digest = hashlib.sha256(record.read_bytes()).hexdigest()

        def installed_version():
            return subprocess.check_output(
                [sys.executable, "-B", "-S", "-m", "pitloop", "--version"],
                env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"}, cwd=installed, text=True,
            ).strip()

        self.assertEqual(installed_version(), f"pitloop {version} (installed RECORD sha256={digest})")
        for ref, kind in (("main", "development"), (f"v{version}", "release")):
            vcs = {"vcs": "git", "requested_revision": ref, "commit_id": "a" * 40}
            record.with_name("direct_url.json").write_text(json.dumps({"vcs_info": vcs}))
            self.assertEqual(installed_version(), f"pitloop {version} ({kind} ref {ref} {'a' * 40})")


if __name__ == "__main__":
    unittest.main()
