"""SHA-pinned scope-boundary exception: unit, real-subprocess CLI E2E, and MCP gate tests."""

from __future__ import annotations

import contextlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ocx import mcp_server
from ocx.gate_policy import check_stage1_prerequisite
from ocx.verifier import (
    ScopeExceptionError, VerificationError, check_scope_boundary, load_scope_exception,
)
from tests.test_mcp_server import GIT_ENV, McpTestCase

SHA_A = "a" * 40
SHA_B = "b" * 40
REASON = "Planner approved a one-off edit to the guarded file"


def exception_body(project: str, task_id: str, head_sha: str, paths, **extra) -> dict:
    body = {"project": project, "task_id": task_id, "head_sha": head_sha,
            "paths": list(paths), "reason": REASON}
    body.update(extra)
    return body


class CheckScopeBoundaryTests(unittest.TestCase):
    def test_allowlist_exception_exempts_only_exact_paths(self):
        changed = ["walled/a.py", "walled/b.py", "docs/out.md", "core.py"]
        kwargs = {"allowed_paths": ["core.py", "walled/"], "hard_wall_paths": ["walled/"]}
        self.assertEqual(check_scope_boundary(changed, **kwargs),
                         ["docs/out.md", "walled/a.py", "walled/b.py"])
        self.assertEqual(check_scope_boundary(changed, excepted_paths=["walled/a.py"], **kwargs),
                         ["docs/out.md", "walled/b.py"])

    def test_exception_also_exempts_out_of_allowlist_path_it_names(self):
        self.assertEqual(
            check_scope_boundary(["docs/out.md"], ["core.py"], excepted_paths=["docs/out.md"]), [])

    def test_denylist_exception(self):
        kwargs = {"scope_mode": "denylist", "hard_wall_paths": ["walled/"]}
        changed = ["walled/a.py", "walled/b.py", "free.py"]
        self.assertEqual(check_scope_boundary(changed, excepted_paths=["walled/a.py"], **kwargs),
                         ["walled/b.py"])

    def test_exception_entries_are_never_patterns_or_prefixes(self):
        kwargs = {"allowed_paths": ["core.py"], "hard_wall_paths": ["walled/"]}
        for entry in ("walled/*", "walled/", "walled", "walled/?.py", "*"):
            with self.subTest(entry=entry):
                self.assertEqual(
                    check_scope_boundary(["walled/a.py"], excepted_paths=[entry], **kwargs),
                    ["walled/a.py"])


class LoadScopeExceptionTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="scope-exc-unit-")
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        self.worktree = root / "worktree"
        self.worktree.mkdir()
        self.outside = root / "outside"
        self.outside.mkdir()

    def load(self, body, *, where=None, raw=None, task_id="t1", project="proj", head=SHA_A):
        target = (where or self.outside) / "exception.json"
        target.write_text(raw if raw is not None else json.dumps(body), encoding="utf-8")
        return load_scope_exception(target, project=project, task_id=task_id,
                                    head_sha=head, worktree=self.worktree)

    def good(self, **extra):
        return exception_body("proj", "t1", SHA_A, ["walled/a.py"], **extra)

    def test_valid_exception_carries_metadata(self):
        loaded = self.load(self.good(approved_by="planner", reference="ticket-1"))
        self.assertEqual(loaded.paths, ("walled/a.py",))
        self.assertEqual(loaded.reason, REASON)
        self.assertEqual(loaded.approved_by, "planner")
        self.assertEqual(loaded.reference, "ticket-1")
        self.assertRegex(loaded.sha256, r"^[0-9a-f]{64}$")
        self.assertEqual(loaded.path, str((self.outside / "exception.json").resolve()))
        self.assertEqual(set(loaded.to_dict()), {"path", "sha256", "paths", "reason",
                                                 "approved_by", "reference"})

    def test_optional_fields_default_to_none(self):
        loaded = self.load(self.good())
        self.assertIsNone(loaded.approved_by)
        self.assertIsNone(loaded.reference)

    def test_error_is_a_verification_error(self):
        self.assertTrue(issubclass(ScopeExceptionError, VerificationError))

    def test_rejections(self):
        cases = {
            "wrong project": exception_body("other", "t1", SHA_A, ["a.py"]),
            "wrong task": exception_body("proj", "t2", SHA_A, ["a.py"]),
            "drifted sha": exception_body("proj", "t1", SHA_B, ["a.py"]),
            "short sha": exception_body("proj", "t1", SHA_A[:12], ["a.py"]),
            "HEAD literal": exception_body("proj", "t1", "HEAD", ["a.py"]),
            "uppercase sha": exception_body("proj", "t1", SHA_A.upper(), ["a.py"]),
            "missing sha": {k: v for k, v in self.good().items() if k != "head_sha"},
            "empty paths": exception_body("proj", "t1", SHA_A, []),
            "paths not list": {**self.good(), "paths": "a.py"},
            "path not string": exception_body("proj", "t1", SHA_A, [3]),
            "empty path": exception_body("proj", "t1", SHA_A, [""]),
            "star": exception_body("proj", "t1", SHA_A, ["walled/*"]),
            "question": exception_body("proj", "t1", SHA_A, ["walled/?.py"]),
            "bracket": exception_body("proj", "t1", SHA_A, ["walled/[ab].py"]),
            "traversal": exception_body("proj", "t1", SHA_A, ["../a.py"]),
            "embedded traversal": exception_body("proj", "t1", SHA_A, ["walled/../walled/a.py"]),
            "absolute": exception_body("proj", "t1", SHA_A, ["/etc/passwd"]),
            "dot": exception_body("proj", "t1", SHA_A, ["."]),
            "dot prefix": exception_body("proj", "t1", SHA_A, ["./walled/a.py"]),
            "trailing slash": exception_body("proj", "t1", SHA_A, ["walled/"]),
            "double slash": exception_body("proj", "t1", SHA_A, ["walled//a.py"]),
            "backslash": exception_body("proj", "t1", SHA_A, ["walled\\a.py"]),
            "one bad of many": exception_body("proj", "t1", SHA_A, ["ok.py", "bad/*"]),
            "missing reason": {k: v for k, v in self.good().items() if k != "reason"},
            "short reason": {**self.good(), "reason": "too sho"},
            "blank reason": {**self.good(), "reason": "        \n\t   "},
            "spread-out short reason": {**self.good(), "reason": "a b c d e f g"},
            "bad approved_by": self.good(approved_by=7),
            "bad reference": self.good(reference=["x"]),
            "unknown field": self.good(extra_field=1),
            "not an object": ["a.py"],
        }
        for name, body in cases.items():
            with self.subTest(name):
                with self.assertRaises(ScopeExceptionError):
                    self.load(body)

    def test_missing_malformed_and_directory_fail(self):
        with self.assertRaises(ScopeExceptionError) as missing:
            load_scope_exception(self.outside / "nope.json", project="proj", task_id="t1",
                                 head_sha=SHA_A, worktree=self.worktree)
        self.assertIn("not found", str(missing.exception))
        for raw in ("{not json", "", "null"):
            with self.subTest(raw=raw), self.assertRaises(ScopeExceptionError):
                self.load(None, raw=raw)
        with self.assertRaises(ScopeExceptionError):
            load_scope_exception(self.outside, project="proj", task_id="t1",
                                 head_sha=SHA_A, worktree=self.worktree)

    def test_in_worktree_exception_rejected(self):
        (self.worktree / "sub").mkdir()
        for where in (self.worktree, self.worktree / "sub"):
            with self.subTest(where=where), self.assertRaises(ScopeExceptionError) as raised:
                self.load(self.good(), where=where)
            self.assertIn("outside the task worktree", str(raised.exception))

    def test_identity_check_rejects_even_when_textual_containment_misses(self):
        # Simulates the case-insensitive bypass on any filesystem: the textual check says
        # "outside", so only the (st_dev, st_ino) identity check can catch the worktree ancestor.
        target = self.worktree / "exception.json"
        target.write_text(json.dumps(self.good()), encoding="utf-8")
        with mock.patch("pathlib.Path.is_relative_to", return_value=False):
            with self.assertRaises(ScopeExceptionError) as raised:
                load_scope_exception(target, project="proj", task_id="t1", head_sha=SHA_A,
                                     worktree=self.worktree)
        self.assertIn("outside the task worktree", str(raised.exception))

    def test_alternate_case_path_cannot_bypass_worktree_check(self):
        swapped = self.worktree.parent / self.worktree.name.swapcase()
        if not swapped.exists() or not os.path.samefile(swapped, self.worktree):
            return  # case-sensitive filesystem: the portable identity tests below cover this logic
        target = self.worktree / "exception.json"
        target.write_text(json.dumps(self.good()), encoding="utf-8")
        with self.assertRaises(ScopeExceptionError) as raised:
            load_scope_exception(swapped / "exception.json", project="proj", task_id="t1",
                                 head_sha=SHA_A, worktree=self.worktree)
        self.assertIn("outside the task worktree", str(raised.exception))
        with self.assertRaises(ScopeExceptionError):
            load_scope_exception(target, project="proj", task_id="t1", head_sha=SHA_A,
                                 worktree=swapped)

    def test_ancestor_identity_match_is_rejected_via_mocked_samefile(self):
        # Portable on case-sensitive filesystems: pretend one ancestor of the exception file
        # is the worktree (as an alternate-case path would be on APFS) and expect rejection.
        target = self.outside / "exception.json"
        target.write_text(json.dumps(self.good()), encoding="utf-8")
        real_samefile = os.path.samefile
        seen: list[str] = []

        def fake_samefile(first, second):
            seen.append(str(first))
            if Path(first) == self.outside.resolve():
                return True
            return real_samefile(first, second)

        with mock.patch("os.path.samefile", side_effect=fake_samefile):
            with self.assertRaises(ScopeExceptionError) as raised:
                load_scope_exception(target, project="proj", task_id="t1", head_sha=SHA_A,
                                     worktree=self.worktree)
        self.assertIn("outside the task worktree", str(raised.exception))
        self.assertEqual(seen[0], str(target.resolve()))  # file checked first, then ancestors
        self.assertIn(str(self.outside.resolve()), seen)

    def test_identity_check_passes_for_unrelated_file_and_checks_every_ancestor(self):
        target = self.outside / "exception.json"
        target.write_text(json.dumps(self.good()), encoding="utf-8")
        real_samefile = os.path.samefile
        seen: list[str] = []

        def spy(first, second):
            seen.append(str(first))
            return real_samefile(first, second)

        with mock.patch("os.path.samefile", side_effect=spy):
            loaded = load_scope_exception(target, project="proj", task_id="t1", head_sha=SHA_A,
                                          worktree=self.worktree)
        self.assertEqual(loaded.paths, ("walled/a.py",))
        resolved = target.resolve()
        self.assertEqual(seen, [str(resolved), *(str(parent) for parent in resolved.parents)])

    def test_identity_check_oserror_fails_closed(self):
        target = self.outside / "exception.json"
        target.write_text(json.dumps(self.good()), encoding="utf-8")
        with mock.patch("os.path.samefile", side_effect=OSError("denied")):
            with self.assertRaises(ScopeExceptionError) as raised:
                load_scope_exception(target, project="proj", task_id="t1", head_sha=SHA_A,
                                     worktree=self.worktree)
        self.assertIn("cannot confirm", str(raised.exception))

    def test_symlink_into_worktree_rejected(self):
        real = self.worktree / "exception.json"
        real.write_text(json.dumps(self.good()), encoding="utf-8")
        link = self.outside / "link.json"
        link.symlink_to(real)
        with self.assertRaises(ScopeExceptionError) as raised:
            load_scope_exception(link, project="proj", task_id="t1", head_sha=SHA_A,
                                 worktree=self.worktree)
        self.assertIn("outside the task worktree", str(raised.exception))


class GitFixtureMixin:
    """Real Git repo with one hard-walled directory; subclasses wire a CLI or MCP front end."""

    def git(self, root, *args):
        return subprocess.run(["git", "-C", str(root), *args], env={**os.environ, **GIT_ENV},
                              check=True, capture_output=True, text=True).stdout.strip()

    def commit_files(self, worktree, files, message="candidate"):
        for rel, content in files.items():
            target = Path(worktree) / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.git(worktree, "add", "-A")
        self.git(worktree, "commit", "-qm", message)
        return self.git(worktree, "rev-parse", "HEAD")


class CliScopeExceptionE2ETests(GitFixtureMixin, unittest.TestCase):
    PROJECT = "repo"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="scope-exc-cli-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.exc_dir = self.root / "exceptions"
        self.exc_dir.mkdir()
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps(
            {"projects": {self.PROJECT: {"hard_wall_paths": ["walled/"]}}}), encoding="utf-8")
        self.db = self.root / "tasks.db"
        self.state = self.root / "state.json"
        self.env = {
            k: v for k, v in os.environ.items()
            if not k.startswith("GIT_") and k not in (
                "PITLOOP_PROFILE", "OCX_ROLE", "CLAUDE_PROJECT_DIR", "OCX_TASK_ID", "OCX_PROJECT",
                "OCX_WORKTREE", "HERDR_PANE_ID", "HERDR_SESSION", "OCX_PLANNER_PANE",
                "OCX_PLANNER_SESSION")
        }
        self.env.update(GIT_ENV, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"),
                        PYTHONDONTWRITEBYTECODE="1", OCX_CONFIG_PATH=str(self.config),
                        PITLOOP_PROFILES_PATH=str(self.root / "no-profiles.toml"),
                        XDG_DATA_HOME=str(self.root / "data"), XDG_CONFIG_HOME=str(self.root / "cfg"),
                        OCX_DB_PATH=str(self.db), OCX_STATE_PATH=str(self.state),
                        OCX_MODELS_PATH=str(self.root / "models.toml"),
                        OCX_DIAGNOSTICS_PATH=str(self.root / "diagnostics.jsonl"))
        self.git(self.repo, "init", "-q", "-b", "main")
        self.git(self.repo, "config", "commit.gpgsign", "false")
        (self.repo / ".gitignore").write_text(".claude/\n__pycache__/\n", encoding="utf-8")
        (self.repo / "core.py").write_text("VALUE = 1\n", encoding="utf-8")
        (self.repo / "walled").mkdir()
        (self.repo / "walled" / "guard.py").write_text("GUARD = 1\n", encoding="utf-8")
        (self.repo / "walled" / "other.py").write_text("OTHER = 1\n", encoding="utf-8")
        self.git(self.repo, "add", ".")
        self.git(self.repo, "commit", "-qm", "initial")
        done = self.run_cli("cut", "candidate", "--repo", str(self.repo), "--goal", "Edit guarded file",
                            "--executor", "claude", "--tier", "2", "--acceptance", "true",
                            "--allow", "core.py", "--allow", "walled/", "--json")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.worktree = Path(json.loads(done.stdout)["task"]["worktree"])
        self.assertFalse(self.exc_dir.is_relative_to(self.worktree))
        self.assertFalse(self.worktree.is_relative_to(self.exc_dir))

    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "pitloop.cli", "--db", str(self.db), "--state-out", str(self.state), *args],
            env=self.env, capture_output=True, text=True, timeout=120,
        )

    def head(self):
        return self.git(self.worktree, "rev-parse", "HEAD")

    def write_exception(self, body=None, *, name="exception.json", where=None, raw=None):
        target = (where or self.exc_dir) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(raw if raw is not None else json.dumps(body), encoding="utf-8")
        return target

    def good_body(self, paths=("walled/guard.py",), **overrides):
        body = exception_body(self.PROJECT, "candidate", self.head(), paths)
        body.update(overrides)
        return body

    def verify(self, exception=None, *extra):
        args = ["verify", "candidate", "--json", *extra]
        if exception is not None:
            args += ["--scope-exception", str(exception)]
        done = self.run_cli(*args)
        try:
            payload = json.loads(done.stdout)
        except ValueError:
            payload = None
        return done, payload

    def scope_check(self, payload):
        return next(c for c in payload["report"]["checks"] if c["name"] == "scope_boundary")

    def receipt(self):
        return json.loads((self.worktree.parent / "candidate.receipt.json").read_text())

    def stage1_prerequisite(self, head):
        # Use the same config the CLI subprocess verified under, so the contract fingerprints match.
        from ocx.config import load_config

        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return check_stage1_prerequisite(conn, project=self.PROJECT, task_id="candidate", head_sha=head,
                                             cfg=load_config(self.config))

    def assert_fails_closed(self, exception, *, expect=None, extra_files=None):
        done, payload = self.verify(exception)
        self.assertNotEqual(done.returncode, 0, done.stdout)
        self.assertIsNotNone(payload, done.stderr)
        check = self.scope_check(payload)
        self.assertFalse(check["passed"], check)
        self.assertFalse(payload["report"]["passed"])
        if expect:
            self.assertIn(expect, check["summary"])
        self.assertFalse(self.stage1_prerequisite(payload["head_sha"]).ok)
        return payload

    # -- positive path ------------------------------------------------------------------------

    def test_baseline_walled_path_fails_without_exception(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        done, payload = self.verify()
        self.assertNotEqual(done.returncode, 0)
        self.assertFalse(self.scope_check(payload)["passed"])
        self.assertNotIn("scope_exception", payload["report"])
        self.assertNotIn("scope_exception", self.receipt()["verify"])

    def test_matching_exception_passes_records_metadata_and_unlocks_review(self):
        head = self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n", "core.py": "VALUE = 2\n"})
        exception = self.write_exception(self.good_body(approved_by="planner", reference="ref-9"))
        done, payload = self.verify(exception)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertTrue(payload["report"]["passed"])
        check = self.scope_check(payload)
        self.assertTrue(check["passed"])
        self.assertIn("excepted", check["summary"])
        meta = payload["report"]["scope_exception"]
        self.assertEqual(meta["path"], str(exception.resolve()))
        self.assertRegex(meta["sha256"], r"^[0-9a-f]{64}$")
        self.assertEqual(meta["paths"], ["walled/guard.py"])
        self.assertEqual(meta["reason"], REASON)
        self.assertEqual(meta["approved_by"], "planner")
        self.assertEqual(meta["reference"], "ref-9")
        self.assertEqual(meta["applied_paths"], ["walled/guard.py"])
        for fragment in (meta["sha256"], str(exception.resolve()), "walled/guard.py",
                         "approved_by=planner", "reference=ref-9", REASON):
            self.assertIn(fragment, check["summary"])
        self.assertEqual(payload["report"]["scope_violations"], [])
        receipt_meta = self.receipt()["verify"]["scope_exception"]
        self.assertEqual(receipt_meta["sha256"], meta["sha256"])
        self.assertEqual(receipt_meta["paths"], ["walled/guard.py"])
        prerequisite = self.stage1_prerequisite(head)
        self.assertTrue(prerequisite.ok, prerequisite)

    def test_review_without_stage1_is_still_refused(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        self.write_exception(self.good_body())  # a file on disk alone unlocks nothing
        refused = self.run_cli("review", "candidate", "--json")
        self.assertNotEqual(refused.returncode, 0, refused.stdout)
        self.assertIn("Stage 1 verification must pass on HEAD", refused.stderr)
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM critic_reviews").fetchone()[0], 0)

    def test_failed_exception_keeps_review_refused(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        self.assert_fails_closed(self.write_exception(self.good_body(head_sha=SHA_A)))
        refused = self.run_cli("review", "candidate", "--json")
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("Stage 1 verification must pass on HEAD", refused.stderr)

    def test_human_output_unchanged_shape_with_exception(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        done = self.run_cli("verify", "candidate", "--scope-exception",
                            str(self.write_exception(self.good_body())))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Verify PASSED", done.stdout)
        self.assertIn("scope_boundary", done.stdout)

    # -- two-sided: what stays blocked ----------------------------------------------------------

    def test_unexcepted_walled_path_still_fails(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n", "walled/other.py": "OTHER = 2\n"})
        payload = self.assert_fails_closed(self.write_exception(self.good_body()))
        check = self.scope_check(payload)
        self.assertIn("walled/other.py", check["output_excerpt"])
        self.assertNotIn("walled/guard.py", check["output_excerpt"])
        self.assertEqual(payload["report"]["scope_violations"], ["walled/other.py"])
        self.assertEqual(payload["report"]["scope_exception"]["applied_paths"], ["walled/guard.py"])

    def test_out_of_scope_path_still_fails_with_exception(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n", "docs/notes.md": "x\n"})
        payload = self.assert_fails_closed(self.write_exception(self.good_body()))
        self.assertEqual(payload["report"]["scope_violations"], ["docs/notes.md"])

    def test_drifted_head_sha_fails(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        exception = self.write_exception(self.good_body())
        self.commit_files(self.worktree, {"core.py": "VALUE = 3\n"}, "drift")
        self.assert_fails_closed(exception, expect="does not match verified HEAD")

    def test_wrong_task_and_project_fail(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        self.assert_fails_closed(self.write_exception(self.good_body(task_id="other-task")),
                                 expect="task_id")
        self.assert_fails_closed(self.write_exception(self.good_body(project="other-project")),
                                 expect="project")

    def test_short_sha_and_head_literal_fail(self):
        head = self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        for pinned in (head[:7], head[:12], head[:39], "HEAD", head.upper()):
            with self.subTest(pinned=pinned):
                self.assert_fails_closed(self.write_exception(self.good_body(head_sha=pinned)),
                                         expect="40-hex")

    def test_wildcard_and_traversal_paths_fail(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        for entry in ("walled/*", "walled/*.py", "walled/guar?.py", "walled/[g]uard.py",
                      "../repo/walled/guard.py", "walled/../walled/guard.py", "/walled/guard.py",
                      "walled/", "./walled/guard.py"):
            with self.subTest(entry=entry):
                self.assert_fails_closed(self.write_exception(self.good_body(paths=[entry])))

    def test_in_worktree_exception_fails(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        inside = self.write_exception(self.good_body(), where=self.worktree)
        self.assert_fails_closed(inside, expect="outside the task worktree")
        nested = self.write_exception(self.good_body(), where=self.worktree / "tmp")
        self.assert_fails_closed(nested, expect="outside the task worktree")

    def test_missing_malformed_and_short_reason_fail(self):
        self.commit_files(self.worktree, {"walled/guard.py": "GUARD = 2\n"})
        self.assert_fails_closed(self.exc_dir / "absent.json", expect="not found")
        self.assert_fails_closed(self.write_exception(raw="{ nope", name="bad.json"), expect="not valid JSON")
        self.assert_fails_closed(self.write_exception(self.good_body(reason="short")), expect="reason")
        self.assert_fails_closed(self.write_exception(self.good_body(paths=[])), expect="paths")
        self.assert_fails_closed(self.exc_dir, expect="not found")  # a directory is not a file

    def test_failed_exception_reports_diagnostic_metadata(self):
        self.commit_files(self.worktree, {"core.py": "VALUE = 2\n"})  # nothing walled changed
        payload = self.assert_fails_closed(self.write_exception(self.good_body(head_sha=SHA_A)))
        meta = payload["report"]["scope_exception"]
        self.assertFalse(meta["valid"])
        self.assertIn("does not match verified HEAD", meta["error"])
        self.assertEqual(self.receipt()["verify"]["scope_exception"]["valid"], False)


class McpScopeExceptionTests(GitFixtureMixin, McpTestCase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.server.config_path.write_text(json.dumps(
            {"projects": {self.repo.name: {"hard_wall_paths": ["src/walled/"]}}}), encoding="utf-8")
        self.task = self.dispatch_task(self.repo, allowed_paths=["src/"])["task"]
        self.worktree = Path(self.task["worktree"])
        self.exc_dir = self.tmp / "exceptions"
        self.exc_dir.mkdir()

    def exception(self, head, paths=("src/walled/guard.py",), name="exception.json", **overrides):
        body = exception_body(self.repo.name, "task-one", head, paths)
        body.update(overrides)
        target = self.exc_dir / name
        target.write_text(json.dumps(body), encoding="utf-8")
        return str(target)

    def critic(self):
        return mock.Mock(side_effect=lambda task, **kw: self.critic_report(task, kw))

    def gate(self, **args):
        with mock.patch.object(mcp_server, "run_critic_review", self.critic()) as critic:
            payload, is_error = self.call("pitloop_gate", {"task_id": "task-one", **args})
        return payload, is_error, critic

    def scope_summary(self, payload):
        return next(c for c in payload["stage1"]["checks"] if c["name"] == "scope_boundary")

    def test_schema_exposes_scope_exception(self):
        tools = self.server.handle_message(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"]["tools"]
        gate = next(t for t in tools if t["name"] == "pitloop_gate")
        self.assertEqual(gate["inputSchema"]["properties"]["scope_exception"]["type"], "string")

    def test_sequential_gate_passes_with_exception_and_reviews(self):
        head = self.commit_files(self.worktree, {"src/walled/guard.py": "G = 2\n"})
        path = self.exception(head, approved_by="planner", reference="ref-9")
        payload, is_error, critic = self.gate(run_review=True, scope_exception=path)
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["stage1"]["passed"], payload)
        self.assertEqual(critic.call_count, 1)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        summary = self.scope_summary(payload)["summary"]
        for fragment in ("excepted", str(Path(path).resolve()), "src/walled/guard.py",
                         "approved_by=planner", "reference=ref-9"):
            self.assertIn(fragment, summary)
        self.assertEqual(payload["stage1"]["scope_exception"]["paths"], ["src/walled/guard.py"])
        receipt = json.loads(Path(payload["receipt_path"]).read_text())
        self.assertEqual(receipt["verify"]["scope_exception"]["reason"], REASON)

    def test_sequential_gate_without_exception_fails_and_skips_review(self):
        self.commit_files(self.worktree, {"src/walled/guard.py": "G = 2\n"})
        payload, _is_error, critic = self.gate(run_review=True)
        self.assertFalse(payload["stage1"]["passed"])
        self.assertEqual(critic.call_count, 0)
        self.assertNotIn("scope_exception", payload["stage1"])

    def test_sequential_gate_unexcepted_path_drift_and_bad_files_fail(self):
        head = self.commit_files(self.worktree, {"src/walled/guard.py": "G = 2\n", "src/walled/x.py": "X = 1\n"})
        exception = self.exception(head)
        for label, args in (
            ("unexcepted path", {"scope_exception": exception}),
            ("missing file", {"scope_exception": str(self.exc_dir / "missing.json")}),
            ("empty string", {"scope_exception": ""}),
        ):
            with self.subTest(label):
                payload, _e, critic = self.gate(run_review=True, **args)
                self.assertFalse(payload["stage1"]["passed"], payload)
                self.assertFalse(self.scope_summary(payload)["passed"])
                self.assertEqual(critic.call_count, 0)
        drifted = self.commit_files(self.worktree, {"src/walled/x.py": "X = 2\n"}, "drift")
        stale = self.exception(head, paths=["src/walled/guard.py", "src/walled/x.py"])
        payload, _e, critic = self.gate(run_review=True, scope_exception=stale)
        self.assertNotEqual(drifted, head)
        self.assertFalse(payload["stage1"]["passed"])
        self.assertIn("does not match verified HEAD", self.scope_summary(payload)["summary"])
        self.assertEqual(critic.call_count, 0)

    def test_sequential_gate_in_worktree_and_short_sha_fail(self):
        head = self.commit_files(self.worktree, {"src/walled/guard.py": "G = 2\n"})
        inside = self.worktree / "exception.json"
        inside.write_text(json.dumps(exception_body(self.repo.name, "task-one", head, ["src/walled/guard.py"])))
        payload, _e, _c = self.gate(scope_exception=str(inside))
        self.assertFalse(payload["stage1"]["passed"])
        self.assertIn("outside the task worktree", self.scope_summary(payload)["summary"])
        payload, _e, _c = self.gate(scope_exception=self.exception(head[:10]))
        self.assertFalse(payload["stage1"]["passed"])
        payload, _e, _c = self.gate(scope_exception=self.exception(head, paths=["src/walled/*"]))
        self.assertFalse(payload["stage1"]["passed"])

    def test_non_string_scope_exception_is_a_tool_error(self):
        self.commit_files(self.worktree, {"src/walled/guard.py": "G = 2\n"})
        payload, is_error, critic = self.gate(scope_exception=["a.json"])
        self.assertTrue(is_error, payload)
        self.assertEqual(critic.call_count, 0)

    def test_parallel_gate_passes_with_exception(self):
        head = self.commit_files(self.worktree, {"src/walled/guard.py": "G = 2\n"})
        payload, is_error, critic = self.gate(parallel_review=True, scope_exception=self.exception(head))
        self.assertFalse(is_error, payload)
        self.assertTrue(payload["stage1"]["passed"], payload)
        self.assertTrue(payload["parallel_review"])
        self.assertEqual(critic.call_count, 1)
        self.assertEqual(payload["stage2"]["verdict"], "approve")
        self.assertEqual(payload["stage1"]["scope_exception"]["paths"], ["src/walled/guard.py"])

    def test_parallel_gate_fails_closed_without_valid_exception(self):
        head = self.commit_files(self.worktree, {"src/walled/guard.py": "G = 2\n"})
        # Each case builds its own distinctly named file lazily, so no case can reuse another's file.
        cases = (
            ("none", None, "1 file(s) outside allowed paths"),
            ("wrong sha", lambda: self.exception(SHA_A, name="wrong-sha.json"),
             "does not match verified HEAD"),
            ("wrong task", lambda: self.exception(head, name="wrong-task.json", task_id="other"),
             "task_id 'other' does not match"),
            ("wrong project", lambda: self.exception(head, name="wrong-project.json", project="elsewhere"),
             "project 'elsewhere' does not match"),
            ("wildcard", lambda: self.exception(head, name="wildcard.json", paths=["src/walled/*"]),
             "must be exact, not a pattern"),
            ("short sha", lambda: self.exception(head, name="short-sha.json", head_sha=head[:10]),
             "40-hex"),
        )
        for label, build, expected in cases:
            with self.subTest(label):
                args = {} if build is None else {"scope_exception": build()}
                payload, _e, critic = self.gate(parallel_review=True, **args)
                self.assertFalse(payload["stage1"]["passed"], payload)
                self.assertEqual(critic.call_count, 0)
                self.assertFalse(payload["passed"])
                check = self.scope_summary(payload)
                self.assertFalse(check["passed"])
                if build is None:
                    self.assertNotIn("Scope exception", check["summary"])
                else:
                    self.assertIn("Scope exception rejected", check["summary"])
                self.assertIn(expected, check["summary"])
        self.assertEqual(sorted(p.name for p in self.exc_dir.iterdir()),
                         ["short-sha.json", "wildcard.json", "wrong-project.json", "wrong-sha.json", "wrong-task.json"])


if __name__ == "__main__":
    unittest.main()
