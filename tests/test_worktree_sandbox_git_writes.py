"""Sandboxed worktree executors may commit and push their packet branch, and nothing else.

Real throwaway Git repositories only. The unit tests are deterministic and need no vendor CLI.
The live probe (`--live-probe`) runs installed harnesses against localhost stubs.
"""

from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from ocx import cli  # noqa: E402
from ocx.adapters import (  # noqa: E402
    AgyAdapter, ClaudeAdapter, CodexAdapter, GeminiAdapter, build_headless_argv,
)
from ocx.containers import build_unattended_harness_argv  # noqa: E402
from ocx.schema import ManagedTask, TaskContract  # noqa: E402
from ocx.verifier import run_verification  # noqa: E402
from ocx.worktree import (  # noqa: E402
    WorktreeError, check_non_packet_refs_unchanged, load_ref_snapshot, ref_snapshot_path,
    resolve_worktree_git_write_paths, save_ref_snapshot, snapshot_non_packet_refs,
)

TASK_ID = "sandbox-task"
PACKET_BRANCH = f"ocx/{TASK_ID}"


def _git_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env.update({
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Synthetic", "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
        "GIT_COMMITTER_NAME": "Synthetic", "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
    })
    env.update(extra or {})
    return env


def run_git(cwd: Path, *args: str, check: bool = True, env: dict[str, str] | None = None):
    return subprocess.run(
        ["git", "-C", str(cwd), *args], capture_output=True, text=True,
        check=check, env=env or _git_env(), timeout=60,
    )


def make_fixture(root: Path) -> dict[str, Path]:
    """Repo with main, other-branch, a tag, a bare remote, a packet worktree and a sibling worktree."""
    repo = root / "repo"
    repo.mkdir(parents=True)
    run_git(repo, "init", "-q", "-b", "main")
    run_git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("fixture\n", encoding="utf-8")
    run_git(repo, "add", "README.md")
    run_git(repo, "commit", "-q", "-m", "init")
    run_git(repo, "branch", "other-branch")
    run_git(repo, "tag", "v0")
    remote = root / "remote.git"
    run_git(root, "init", "-q", "--bare", str(remote))
    run_git(repo, "remote", "add", "origin", str(remote))
    run_git(repo, "push", "-q", "origin", "main", "other-branch")
    worktree = repo / ".claude" / "worktrees" / TASK_ID
    run_git(repo, "worktree", "add", "-q", "-b", PACKET_BRANCH, str(worktree), "main")
    sibling = repo / ".claude" / "worktrees" / "sibling-task"
    run_git(repo, "worktree", "add", "-q", "-b", "ocx/sibling-task", str(sibling), "main")
    common = Path(run_git(worktree, "rev-parse", "--git-common-dir").stdout.strip())
    common = (common if common.is_absolute() else worktree / common).resolve()
    git_dir = Path(run_git(worktree, "rev-parse", "--absolute-git-dir").stdout.strip()).resolve()
    sibling_git_dir = Path(run_git(sibling, "rev-parse", "--absolute-git-dir").stdout.strip()).resolve()
    return {
        "repo": repo, "remote": remote, "worktree": worktree, "sibling": sibling,
        "common": common, "git_dir": git_dir, "sibling_git_dir": sibling_git_dir,
    }


def commit_in(worktree: Path, name: str = "feature.txt", text: str = "work\n") -> str:
    (worktree / name).write_text(text, encoding="utf-8")
    run_git(worktree, "add", name)
    run_git(worktree, "commit", "-q", "-m", f"add {name}")
    return run_git(worktree, "rev-parse", "HEAD").stdout.strip()


class _FixtureCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        environment = patch.dict(os.environ, _git_env(), clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        self.fx = make_fixture(self.root)
        self.common = self.fx["common"]
        self.worktree = self.fx["worktree"]

    def expected_paths(self) -> tuple[str, ...]:
        c = self.common
        return tuple(str(p) for p in (
            self.fx["git_dir"], c / "objects", c / "refs", c / "logs",
            c / "packed-refs", c / "packed-refs.lock", c / "packed-refs.new",
        ))

    def contract(self, **changes) -> TaskContract:
        return replace(TaskContract(
            task_id=TASK_ID, project="fixture", repo_root=str(self.fx["repo"]),
            goal="Commit on the packet branch.", worktree=str(self.worktree),
            branch=PACKET_BRANCH,
        ), **changes)


class PathDerivationTests(_FixtureCase):
    def test_linked_worktree_derives_exact_narrow_paths(self) -> None:
        self.assertEqual(resolve_worktree_git_write_paths(self.worktree), self.expected_paths())
        self.assertEqual(
            self.fx["git_dir"], (self.common / "worktrees" / TASK_ID).resolve(),
        )

    def test_never_returns_common_dir_config_hooks_or_sibling(self) -> None:
        paths = resolve_worktree_git_write_paths(self.worktree)
        forbidden = [
            self.common, self.common / "config", self.common / "hooks",
            self.common / "worktrees", self.fx["sibling_git_dir"],
        ]
        for path in forbidden:
            self.assertNotIn(str(path), paths)
        for path in paths:
            self.assertFalse(path.startswith(str(self.fx["sibling_git_dir"])), path)
            self.assertFalse(path.startswith(str(self.common / "hooks")), path)
            self.assertNotEqual(Path(path), self.common)
        # The sibling's own derivation is symmetric: it never gets this worktree's Git dir.
        self.assertNotIn(str(self.fx["git_dir"]), resolve_worktree_git_write_paths(self.fx["sibling"]))

    def test_existing_dirs_only_keeps_existing_directories(self) -> None:
        run_git(self.fx["repo"], "pack-refs", "--all")
        self.assertTrue((self.common / "packed-refs").is_file())
        paths = resolve_worktree_git_write_paths(self.worktree, existing_dirs_only=True)
        self.assertEqual(paths, self.expected_paths()[:4])
        self.assertTrue(all(Path(path).is_dir() for path in paths))

    def test_without_packed_refs_locks(self) -> None:
        paths = resolve_worktree_git_write_paths(self.worktree, include_packed_refs_locks=False)
        self.assertEqual(paths, self.expected_paths()[:4])

    def test_primary_checkout_missing_and_plain_dirs_return_empty(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        self.assertEqual(resolve_worktree_git_write_paths(self.fx["repo"]), ())
        self.assertEqual(resolve_worktree_git_write_paths(self.root / "missing"), ())
        self.assertEqual(resolve_worktree_git_write_paths(plain), ())

    def test_git_location_overrides_do_not_redirect_derivation(self) -> None:
        with patch.dict(os.environ, {"GIT_DIR": str(self.common), "GIT_COMMON_DIR": str(self.root)}):
            self.assertEqual(resolve_worktree_git_write_paths(self.worktree), self.expected_paths())


def _pairs(argv, flag: str) -> list[str]:
    return [argv[i + 1] for i, tok in enumerate(argv[:-1]) if tok == flag]


class HarnessArgvTests(_FixtureCase):
    def test_codex_restricted_plan_adds_all_seven_paths_after_sandbox(self) -> None:
        plan = CodexAdapter().build_launch_plan(self.contract(), prompt_text="Do it.", restricted=True)
        argv = list(plan.argv)
        start = argv.index("--sandbox")
        self.assertEqual(argv[start:start + 2], ["--sandbox", "workspace-write"])
        expected = [tok for path in self.expected_paths() for tok in ("--add-dir", path)]
        self.assertEqual(argv[start + 2:start + 2 + len(expected)], expected)
        self.assertEqual(argv[-1], "Do it.")
        self.assertEqual(plan.herdr_args[plan.herdr_prompt_slot[0]], "Do it.")
        again = CodexAdapter().build_launch_plan(self.contract(), prompt_text="Do it.", restricted=True)
        self.assertEqual(again.argv, plan.argv)

    def test_codex_unrestricted_plan_has_no_add_dir(self) -> None:
        plan = CodexAdapter().build_launch_plan(self.contract(), prompt_text="Do it.")
        self.assertNotIn("--add-dir", plan.argv)

    def test_codex_headless_argv_adds_paths_once_and_is_idempotent(self) -> None:
        for restricted in (False, True):
            with self.subTest(restricted=restricted):
                plan = CodexAdapter().build_launch_plan(
                    self.contract(), prompt_text="-dash prompt", restricted=restricted,
                )
                headless = build_headless_argv(plan)
                self.assertEqual(headless[:2], ("codex", "exec"))
                self.assertEqual(sorted(_pairs(headless, "--add-dir")), sorted(self.expected_paths()))
                self.assertEqual(headless.count("--sandbox"), 1)
                self.assertEqual(headless[headless.index("--sandbox") + 1], "workspace-write")
                self.assertEqual(headless[-2:], ("--", "-dash prompt"))
                self.assertEqual(build_headless_argv(replace(plan, argv=headless)), headless)

    def test_codex_headless_skips_paths_for_other_sandbox_modes(self) -> None:
        plan = CodexAdapter().build_launch_plan(self.contract(), prompt_text="x")
        for extra in (("--sandbox", "read-only"), ("--dangerously-bypass-approvals-and-sandbox",)):
            with self.subTest(extra=extra):
                argv = (plan.argv[0], *extra, *plan.argv[1:])
                self.assertNotIn("--add-dir", build_headless_argv(replace(plan, argv=argv)))

    def test_codex_unattended_argv_adds_paths_once(self) -> None:
        plan = CodexAdapter().build_launch_plan(self.contract(), prompt_text="Do it.", restricted=True)
        first = build_unattended_harness_argv(
            "codex", list(plan.argv), workdir=str(self.worktree), restricted=True,
        )
        self.assertEqual(sorted(_pairs(first, "--add-dir")), sorted(self.expected_paths()))
        self.assertEqual(first[first.index("--sandbox") + 1], "workspace-write")
        second = build_unattended_harness_argv("codex", first, workdir=str(self.worktree), restricted=True)
        self.assertEqual(second, first)
        bare = build_unattended_harness_argv(
            "codex", ["codex", "--cd", str(self.worktree), "-"], workdir=str(self.worktree), restricted=True,
        )
        self.assertEqual(sorted(_pairs(bare, "--add-dir")), sorted(self.expected_paths()))
        in_container = build_unattended_harness_argv(
            "codex", list(plan.argv), workdir="/workspace", restricted=True, in_container=True,
        )
        self.assertNotIn("--add-dir", in_container)

    def test_claude_restricted_places_add_dir_before_effort(self) -> None:
        dirs = list(self.expected_paths()[:4])
        for prompt in ("Do it.", "-starts with a dash", "--looks-like-a-flag"):
            with self.subTest(prompt=prompt):
                plan = ClaudeAdapter().build_launch_plan(
                    self.contract(), prompt_text=prompt, restricted=True,
                )
                argv = list(plan.argv)
                add = argv.index("--add-dir")
                effort = argv.index("--effort")
                self.assertEqual(argv[add + 1:effort], dirs)
                self.assertLess(effort, len(argv) - 1)
                self.assertEqual(argv[-1], prompt)
                self.assertEqual(argv[-3:-1], ["--permission-mode", "auto"])
                slot = plan.herdr_prompt_slot
                self.assertEqual(plan.herdr_args[slot[0]:slot[1]], (prompt,))
                self.assertEqual(argv[1 + slot[0]], prompt)
                headless = build_headless_argv(plan)
                self.assertEqual(headless[-1], prompt)
                self.assertNotEqual(headless[-2], dirs[-1])
                unattended = build_unattended_harness_argv(
                    "claude", argv, workdir=str(self.worktree), restricted=True,
                )
                self.assertEqual(unattended[-1], prompt)
                self.assertEqual(unattended[unattended.index("--add-dir") + 1:unattended.index("--effort")], dirs)
        plain = ClaudeAdapter().build_launch_plan(self.contract(), prompt_text="x")
        self.assertNotIn("--add-dir", plain.argv)

    def test_agy_restricted_emits_repeatable_add_dir_with_sandbox(self) -> None:
        plan = AgyAdapter().build_launch_plan(self.contract(), prompt_text="Do it.", restricted=True)
        self.assertIn("--sandbox", plan.argv)
        self.assertEqual(_pairs(plan.argv, "--add-dir"), list(self.expected_paths()[:4]))
        unattended = build_unattended_harness_argv("agy", list(plan.argv), workdir=str(self.worktree), restricted=True)
        self.assertIn("--sandbox", unattended)
        self.assertEqual(_pairs(unattended, "--add-dir"), list(self.expected_paths()[:4]))
        self.assertNotIn("--add-dir", AgyAdapter().build_launch_plan(self.contract(), prompt_text="x").argv)

    def test_gemini_restricted_emits_include_directories_with_sandbox(self) -> None:
        plan = GeminiAdapter().build_launch_plan(self.contract(), prompt_text="Do it.", restricted=True)
        self.assertIn("--sandbox", plan.argv)
        self.assertEqual(_pairs(plan.argv, "--include-directories"), list(self.expected_paths()[:4]))
        unattended = build_unattended_harness_argv(
            "gemini", list(plan.argv), workdir=str(self.worktree), restricted=True,
        )
        self.assertIn("--sandbox", unattended)
        self.assertEqual(_pairs(unattended, "--include-directories"), list(self.expected_paths()[:4]))
        self.assertNotIn(
            "--include-directories", GeminiAdapter().build_launch_plan(self.contract(), prompt_text="x").argv,
        )

    def test_primary_checkout_plans_are_unchanged(self) -> None:
        contract = self.contract(worktree=str(self.fx["repo"]))
        for adapter in (CodexAdapter(), ClaudeAdapter(), AgyAdapter(), GeminiAdapter()):
            with self.subTest(adapter=adapter.kind):
                plan = adapter.build_launch_plan(contract, prompt_text="x", restricted=True)
                self.assertNotIn("--add-dir", plan.argv)
                self.assertNotIn("--include-directories", plan.argv)


def managed_task(fx: dict[str, Path], **changes) -> ManagedTask:
    return replace(ManagedTask(
        project="fixture", task_id=TASK_ID, repo_root=str(fx["repo"]), branch=PACKET_BRANCH,
        base_ref="main", base_sha=None, worktree=str(fx["worktree"]), goal="Commit.",
        acceptance_cmd=None, allowed_paths=("feature.txt",), tier=2, executor="codex",
        model="synthetic", state="verifying", herdr_pane_id=None, herdr_agent=None,
        herdr_state=None, backend=None, review_rounds=0, last_review_lane=None, reason=None,
        created_at="2026-12-01T10:00:00Z", updated_at="2026-12-01T10:00:00Z",
        started_at=None, completed_at=None,
    ), **changes)


class RefSnapshotTests(_FixtureCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = self.fx["repo"]
        self.task = managed_task(self.fx)
        self.baseline = snapshot_non_packet_refs(self.repo, PACKET_BRANCH)
        self.snapshot = ref_snapshot_path(self.worktree, TASK_ID)

    def save(self, **changes) -> None:
        fields = dict(project="fixture", task_id=TASK_ID, attempt_id=1,
                      packet_branch=PACKET_BRANCH, refs=self.baseline)
        fields.update(changes)
        save_ref_snapshot(self.snapshot, **fields)

    def ref_check(self, report):
        return next(check for check in report.checks if check.name == "ref_snapshot")

    def test_snapshot_excludes_packet_and_remote_refs(self) -> None:
        self.assertIn("refs/heads/main", self.baseline)
        self.assertIn("refs/heads/other-branch", self.baseline)
        self.assertIn("refs/tags/v0", self.baseline)
        self.assertIn("refs/heads/ocx/sibling-task", self.baseline)
        self.assertNotIn(f"refs/heads/{PACKET_BRANCH}", self.baseline)
        self.assertFalse(any(name.startswith("refs/remotes/") for name in self.baseline))
        self.assertEqual(snapshot_non_packet_refs(self.repo, f"refs/heads/{PACKET_BRANCH}"), self.baseline)

    def test_snapshot_lives_outside_the_worktree(self) -> None:
        self.assertEqual(self.snapshot, self.worktree.parent / f"{TASK_ID}.refs-snapshot.json")
        self.assertNotIn(self.worktree, self.snapshot.parents)

    def test_packet_commit_and_push_pass(self) -> None:
        commit_in(self.worktree)
        run_git(self.worktree, "push", "-q", "origin", PACKET_BRANCH)
        self.assertEqual(check_non_packet_refs_unchanged(self.repo, PACKET_BRANCH, self.baseline), (True, []))
        self.save()
        report = run_verification(self.task)
        self.assertTrue(self.ref_check(report).passed)
        self.assertTrue(report.passed, [c.summary for c in report.checks if not c.passed])
        explicit = run_verification(self.task, baseline_refs=self.baseline)
        self.assertTrue(self.ref_check(explicit).passed)

    def test_non_packet_ref_mutations_fail_closed(self) -> None:
        head = commit_in(self.worktree)
        mutations = {
            "moved other-branch": ("branch", "-f", "other-branch", head),
            "moved main": ("update-ref", "refs/heads/main", head),
            "added tag": ("tag", "stray", head),
            "added stray ref": ("update-ref", "refs/preflight/stray", head),
            "deleted branch": ("branch", "-D", "other-branch"),
        }
        self.save()
        for label, command in mutations.items():
            with self.subTest(label=label):
                before = snapshot_non_packet_refs(self.repo, PACKET_BRANCH)
                run_git(self.repo, *command)
                ok, violations = check_non_packet_refs_unchanged(self.repo, PACKET_BRANCH, self.baseline)
                self.assertFalse(ok)
                self.assertTrue(violations and all("->" in line for line in violations), violations)
                report = run_verification(self.task)
                self.assertFalse(self.ref_check(report).passed)
                self.assertFalse(report.passed)
                explicit = run_verification(self.task, baseline_refs=self.baseline)
                self.assertFalse(self.ref_check(explicit).passed)
                # Restore so each mutation is judged alone.
                after = snapshot_non_packet_refs(self.repo, PACKET_BRANCH)
                for name in set(after) - set(before):
                    run_git(self.repo, "update-ref", "-d", name)
                for name, sha in before.items():
                    if after.get(name) != sha:
                        run_git(self.repo, "update-ref", name, sha)
                self.assertEqual(snapshot_non_packet_refs(self.repo, PACKET_BRANCH), before)

    def test_corrupt_or_mismatched_snapshot_fails_closed(self) -> None:
        commit_in(self.worktree)
        cases = {
            "not json": "{not json",
            "wrong shape": json.dumps(["refs"]),
            "bad sha": json.dumps({"project": "fixture", "task_id": TASK_ID, "attempt_id": 1,
                                   "packet_branch": PACKET_BRANCH, "refs": {"refs/heads/main": "zz"}}),
            "missing refs": json.dumps({"project": "fixture", "task_id": TASK_ID, "attempt_id": 1,
                                        "packet_branch": PACKET_BRANCH}),
        }
        for label, text in cases.items():
            with self.subTest(label=label):
                self.snapshot.write_text(text, encoding="utf-8")
                with self.assertRaises(WorktreeError):
                    load_ref_snapshot(self.snapshot)
                report = run_verification(self.task)
                self.assertFalse(self.ref_check(report).passed)
                self.assertFalse(report.passed)
        for label, changes in {
            "other attempt": {"attempt_id": 2}, "other branch": {"packet_branch": "ocx/elsewhere"},
            "other task": {"task_id": "other-task"}, "other project": {"project": "elsewhere"},
        }.items():
            with self.subTest(label=label):
                self.save(**changes)
                report = run_verification(self.task)
                self.assertFalse(self.ref_check(report).passed)
                self.assertFalse(report.passed)

    def test_no_snapshot_keeps_legacy_reports_unchanged(self) -> None:
        commit_in(self.worktree)
        report = run_verification(self.task)
        self.assertNotIn("ref_snapshot", [check.name for check in report.checks])

    def test_retry_preserves_original_launch_baseline(self) -> None:
        task = replace(self.task, attempt_id=3)
        path = cli._ensure_launch_ref_snapshot(task, self.worktree)
        self.assertEqual(path, self.snapshot)
        original = self.snapshot.read_bytes()
        head = commit_in(self.worktree)
        run_git(self.repo, "branch", "-f", "other-branch", head)
        cli._ensure_launch_ref_snapshot(task, self.worktree)  # retry, same attempt and branch
        self.assertEqual(self.snapshot.read_bytes(), original)
        self.assertIn("other-branch", cli._ref_snapshot_violation(task, self.worktree))
        self.assertFalse(self.ref_check(run_verification(task, attempt_id=3)).passed)
        # A new attempt takes a fresh baseline.
        cli._ensure_launch_ref_snapshot(replace(task, attempt_id=4), self.worktree)
        self.assertEqual(load_ref_snapshot(self.snapshot)["attempt_id"], 4)
        self.assertIsNone(cli._ref_snapshot_violation(replace(task, attempt_id=4), self.worktree))

    def test_unreadable_baseline_is_never_replaced(self) -> None:
        self.snapshot.write_text("{broken", encoding="utf-8")
        cli._ensure_launch_ref_snapshot(self.task, self.worktree)
        self.assertEqual(self.snapshot.read_text(encoding="utf-8"), "{broken")
        self.assertIn("fail closed", cli._ref_snapshot_violation(self.task, self.worktree))

    def test_clean_removes_snapshot_sidecar(self) -> None:
        from ocx.worktree import remove_worktree

        self.save()
        remove_worktree(self.repo, self.worktree, branch=PACKET_BRANCH, base_ref="main")
        self.assertFalse(self.snapshot.exists())


_FAKE_CODEX = r'''#!{python}
import os, subprocess, sys
from pathlib import Path
open(os.environ["LAUNCH_CAPTURE"], "w").write("\n".join(sys.argv[1:]))
cwd = Path.cwd()
(cwd / "feature.txt").write_text("from worker\n")
subprocess.run(["git", "add", "feature.txt"], check=True)
subprocess.run(["git", "commit", "-q", "-m", "worker commit"], check=True)
if os.environ.get("MOVE_OTHER") == "1":
    subprocess.run(["git", "branch", "-f", "other-branch", "HEAD"], check=True)
'''


class RunWaitRefGuardTests(unittest.TestCase):
    """Drive the real CLI with a synthetic codex worker on PATH."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        binaries = self.root / "bin"
        binaries.mkdir()
        codex = binaries / "codex"
        codex.write_text(_FAKE_CODEX.replace("{python}", sys.executable), encoding="utf-8")
        codex.chmod(0o755)
        self.capture = self.root / "argv.txt"
        # A minimal, explicit environment: nothing from the developer's shell (profiles, OCX_*) leaks in.
        self.env = {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Synthetic", "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
            "GIT_COMMITTER_NAME": "Synthetic", "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
            "PATH": str(binaries) + os.pathsep + os.environ.get("PATH", os.defpath),
            "HOME": str(self.root / "home"),
            "PYTHONPATH": str(SRC),
            "XDG_DATA_HOME": str(self.root / "xdg"), "XDG_CONFIG_HOME": str(self.root / "cfg"),
            "OCX_DB_PATH": str(self.root / "ocx.db"), "OCX_STATE_PATH": str(self.root / "state.json"),
            "OCX_DIAGNOSTICS_PATH": str(self.root / "diag.jsonl"),
            "OCX_MODELS_PATH": str(self.root / "models.toml"),
            "OCX_CONFIG_PATH": str(self.root / "config.json"),
            "PITLOOP_PROFILES_PATH": str(self.root / "no-profiles.toml"),
            "LAUNCH_CAPTURE": str(self.capture),
        }
        (self.root / "home").mkdir()
        run_git(self.repo, "init", "-q", "-b", "main", env=self.env)
        (self.repo / "README.md").write_text("demo\n", encoding="utf-8")
        run_git(self.repo, "add", "README.md", env=self.env)
        run_git(self.repo, "commit", "-q", "-m", "init", env=self.env)
        run_git(self.repo, "branch", "other-branch", env=self.env)
        self.cli("cut", TASK_ID, "--repo", str(self.repo), "--executor", "codex",
                 "--goal", "Add feature.txt", "--allow", "feature.txt", "--acceptance", "true", "--json")
        self.worktree = self.repo / ".claude" / "worktrees" / TASK_ID

    def cli(self, *args: str) -> dict:
        done = subprocess.run(
            [sys.executable, "-m", "ocx.cli", *args], cwd=self.repo, env=self.env,
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        return json.loads(done.stdout)

    def run_worker(self, move_other: bool) -> dict:
        self.env["MOVE_OTHER"] = "1" if move_other else "0"
        return self.cli("run", TASK_ID, "--backend", "subprocess", "--wait", "--json")

    def test_packet_only_worker_succeeds(self) -> None:
        payload = self.run_worker(move_other=False)
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["task"]["state"], "ready_to_merge", payload["task"].get("reason"))
        self.assertTrue(ref_snapshot_path(self.worktree, TASK_ID).is_file())
        argv = self.capture.read_text(encoding="utf-8").splitlines()
        self.assertEqual(argv[0], "exec")
        self.assertEqual(
            sorted(_pairs(argv, "--add-dir")), sorted(resolve_worktree_git_write_paths(self.worktree)),
        )

    def test_worker_moving_another_branch_fails_even_with_exit_zero(self) -> None:
        payload = self.run_worker(move_other=True)
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["task"]["state"], "failed")
        self.assertIn("non-packet local Git ref(s) modified", payload["task"]["reason"])
        self.assertIn("refs/heads/other-branch", payload["task"]["reason"])


# --- Live local-stub probe (opt-in: python3 tests/test_worktree_sandbox_git_writes.py --live-probe) ---


if __name__ == "__main__":
    unittest.main()
