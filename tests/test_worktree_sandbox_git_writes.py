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
from ocx.sandbox_browser import attach_sandbox_browser_note  # noqa: E402
from ocx.verifier import run_verification  # noqa: E402
from ocx.worktree import (  # noqa: E402
    WorktreeError, check_non_packet_refs_unchanged, load_ref_snapshot, ref_snapshot_path,
    resolve_credential_helper_write_paths, resolve_worktree_git_write_paths, save_ref_snapshot, snapshot_non_packet_refs,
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


# --- Authenticated localhost smart-HTTP Git remote and a CLI-like credential helper -----

_HELPER_USER = "probe-user"
_HELPER_PASSWORD = "probe-password-not-a-secret"

_CREDENTIAL_HELPER = r'''#!{python}
"""Throwaway Git credential helper that behaves like a CLI-backed one (for example the Azure CLI).

Unless AZURE_LOGGING_ENABLE_LOG_FILE is "false" it first writes a command log under its
config dir, as such CLIs do; when that dir is read-only it fails, so git push fails too.
"""
import os
import sys
from pathlib import Path

LOG_DIR = Path({log_dir!r})
operation = sys.argv[1] if len(sys.argv) > 1 else ""
sys.stdin.read()
if operation != "get":
    sys.exit(0)
if os.environ.get("AZURE_LOGGING_ENABLE_LOG_FILE", "").strip().lower() != "false":
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        (LOG_DIR / f"command-{{os.getpid()}}.log").write_text("credential get\n", encoding="utf-8")
    except OSError as error:
        print(f"credential helper: cannot write command log: {{error}}", file=sys.stderr)
        sys.exit(1)
print("username={user}")
print("password={password}")
'''


def write_credential_helper(path: Path, log_dir: Path) -> Path:
    path.write_text(_CREDENTIAL_HELPER.format(
        python=sys.executable, log_dir=str(log_dir), user=_HELPER_USER, password=_HELPER_PASSWORD,
    ), encoding="utf-8")
    path.chmod(0o755)
    return path


class GitHttpServer:
    """A 127.0.0.1 smart-HTTP Git server (git http-backend) that requires HTTP Basic auth."""

    def __init__(self, project_root: Path) -> None:
        import base64
        import http.server
        import threading

        backend = Path(subprocess.run(
            ["git", "--exec-path"], capture_output=True, text=True, check=True,
        ).stdout.strip()) / "git-http-backend"
        expected = "Basic " + base64.b64encode(f"{_HELPER_USER}:{_HELPER_PASSWORD}".encode()).decode()
        self.authorized = 0
        self.unauthorized = 0
        server_ref = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                pass

            def _body(self) -> bytes:
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                    chunks = []
                    while True:
                        size = int(self.rfile.readline().strip().split(b";")[0], 16)
                        if size == 0:
                            self.rfile.readline()
                            return b"".join(chunks)
                        chunks.append(self.rfile.read(size))
                        self.rfile.readline()
                return self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))

            def _handle(self) -> None:
                body = self._body()
                if self.headers.get("Authorization", "") != expected:
                    server_ref.unauthorized += 1
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="pitloop-probe"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                server_ref.authorized += 1
                path, _, query = self.path.partition("?")
                env = {
                    "PATH": os.environ.get("PATH", os.defpath), "GIT_PROJECT_ROOT": str(project_root),
                    "GIT_HTTP_EXPORT_ALL": "1", "PATH_INFO": path, "QUERY_STRING": query,
                    "REQUEST_METHOD": self.command, "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(body)), "REMOTE_USER": _HELPER_USER,
                    "REMOTE_ADDR": "127.0.0.1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                }
                if self.headers.get("Content-Encoding"):
                    env["HTTP_CONTENT_ENCODING"] = self.headers["Content-Encoding"]
                if self.headers.get("Git-Protocol"):
                    env["GIT_PROTOCOL"] = self.headers["Git-Protocol"]
                output = subprocess.run([str(backend)], input=body, env=env, capture_output=True).stdout
                separator = b"\r\n\r\n" if b"\r\n\r\n" in output else b"\n\n"
                head, _, payload = output.partition(separator)
                status, headers = 200, []
                for line in head.decode("latin-1").splitlines():
                    name, _, value = line.partition(":")
                    if name.lower() == "status":
                        status = int(value.strip().split()[0])
                    elif name:
                        headers.append((name, value.strip()))
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _handle
            do_POST = _handle

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def url(self, repo_name: str) -> str:
        return f"http://127.0.0.1:{self.port}/{repo_name}"

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def make_http_remote(root: Path, repo: Path) -> tuple[Path, "GitHttpServer"]:
    """A bare repo served over authenticated HTTP, seeded with main and other-branch."""
    served = root / "served"
    served.mkdir(parents=True)
    bare = served / "http-remote.git"
    run_git(root, "init", "-q", "--bare", str(bare))
    run_git(bare, "config", "http.receivepack", "true")
    run_git(repo, "push", "-q", str(bare), "main", "other-branch")
    return bare, GitHttpServer(served)


def make_read_only_log_dir(root: Path) -> Path:
    """A CLI config dir whose command-log dir refuses writes (even for root: it is a file)."""
    config = root / "cli-config"
    config.mkdir()
    blocker = config / "commands"
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        blocker.write_text("not a directory\n", encoding="utf-8")
    else:
        blocker.mkdir()
        blocker.chmod(0o555)
    return blocker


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

    def _azure_dir(self) -> Path:
        azure = self.root / "azure-config"
        (azure / "commands").mkdir(parents=True)
        for name in ("azureProfile.json", "msal_token_cache.json", "msal_token_cache.bin", "az.sess"):
            (azure / name).write_text("{}", encoding="utf-8")
        return azure

    def test_no_azure_credential_helper_derives_no_credential_paths(self) -> None:
        azure = self._azure_dir()
        env = {"AZURE_CONFIG_DIR": str(azure)}
        self.assertEqual(resolve_credential_helper_write_paths(self.worktree, env=env), ())
        for helper in ("store", "cache --timeout=60", "/usr/local/bin/hazard-helper", "!lazy-credential"):
            with self.subTest(helper=helper):
                run_git(self.fx["repo"], "config", "credential.helper", helper)
                self.assertEqual(resolve_credential_helper_write_paths(self.worktree, env=env), ())
        with patch.dict(os.environ, env):
            self.assertEqual(resolve_worktree_git_write_paths(self.worktree), self.expected_paths())

    def test_azure_credential_helper_derives_only_the_session_file(self) -> None:
        azure = self._azure_dir()
        session = str((azure / "az.sess").resolve())
        env = {"AZURE_CONFIG_DIR": str(azure)}
        for key, helper in (
            ("credential.helper", "!az account get-access-token --query accessToken -o tsv"),
            ("credential.https://dev.example.invalid.helper", "/opt/tools/azure-cli-credential-helper"),
            ("credential.helper", "!/usr/local/bin/git-az-credential get"),
        ):
            with self.subTest(helper=helper):
                run_git(self.fx["repo"], "config", "--unset-all", "credential.helper", check=False)
                run_git(self.fx["repo"], "config", key, helper)
                self.assertEqual(resolve_credential_helper_write_paths(self.worktree, env=env), (session,))
                run_git(self.fx["repo"], "config", "--unset-all", key, check=False)
        run_git(self.fx["repo"], "config", "credential.helper", "!az account get-access-token")
        with patch.dict(os.environ, env):
            paths = resolve_worktree_git_write_paths(self.worktree)
            plan = CodexAdapter().build_launch_plan(self.contract(), prompt_text="x", restricted=True)
        self.assertEqual(paths, (*self.expected_paths(), session))
        self.assertIn(session, _pairs(plan.argv, "--add-dir"))
        for refused in (azure, azure / "commands", azure / "azureProfile.json",
                        azure / "msal_token_cache.json", azure / "msal_token_cache.bin"):
            self.assertNotIn(str(refused.resolve()), paths)
        # The default config dir is <HOME>/.azure, and a missing dir derives nothing.
        home = self.root / "home"
        (home / ".azure").mkdir(parents=True)
        self.assertEqual(
            resolve_credential_helper_write_paths(self.worktree, env={"HOME": str(home)}),
            (str((home / ".azure" / "az.sess").resolve()),),
        )
        self.assertEqual(
            resolve_credential_helper_write_paths(self.worktree, env={"AZURE_CONFIG_DIR": str(self.root / "none")}),
            (),
        )

    def test_existing_dirs_only_never_opens_the_session_file(self) -> None:
        azure = self._azure_dir()
        run_git(self.fx["repo"], "config", "credential.helper", "!az account get-access-token")
        env = {"AZURE_CONFIG_DIR": str(azure)}
        self.assertEqual(resolve_credential_helper_write_paths(self.worktree, existing_dirs_only=True, env=env), ())
        with patch.dict(os.environ, env):
            self.assertEqual(
                resolve_worktree_git_write_paths(self.worktree, existing_dirs_only=True), self.expected_paths()[:4],
            )
            self.assertEqual(
                resolve_worktree_git_write_paths(self.worktree, include_packed_refs_locks=False),
                self.expected_paths()[:4],
            )
            claude = ClaudeAdapter().build_launch_plan(self.contract(), prompt_text="x", restricted=True)
        self.assertNotIn(str((azure / "az.sess").resolve()), claude.argv)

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
        prompt = attach_sandbox_browser_note("Do it.", restricted=True)
        self.assertEqual(argv[-1], prompt)
        self.assertEqual(plan.herdr_args[plan.herdr_prompt_slot[0]], prompt)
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
                # Always an explicit sandbox; never --approve-for-me (codex-cli exits 2 on the pair).
                self.assertEqual(headless.count("--sandbox"), 1)
                self.assertEqual(headless[headless.index("--sandbox") + 1], "workspace-write")
                self.assertNotIn("--approve-for-me", headless)
                self.assertEqual(headless.count('approval_policy="never"'), 1)
                expected_prompt = attach_sandbox_browser_note("-dash prompt", restricted=True) if restricted else "-dash prompt"
                self.assertEqual(headless[-2:], ("--", expected_prompt))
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
        self.assertNotIn("--approve-for-me", first)
        self.assertIn('approval_policy="never"', first)
        second = build_unattended_harness_argv("codex", first, workdir=str(self.worktree), restricted=True)
        self.assertEqual(second, first)
        bare = build_unattended_harness_argv(
            "codex", ["codex", "--cd", str(self.worktree), "-"], workdir=str(self.worktree), restricted=True,
        )
        self.assertEqual(sorted(_pairs(bare, "--add-dir")), sorted(self.expected_paths()))
        self.assertEqual(bare[bare.index("--sandbox") + 1], "workspace-write")
        self.assertIn('approval_policy="never"', bare)
        self.assertNotIn("--approve-for-me", bare)
        stray = build_unattended_harness_argv(
            "codex", ["codex", "--sandbox", "workspace-write", "--approve-for-me", "-"],
            workdir=str(self.worktree), restricted=True,
        )
        self.assertNotIn("--approve-for-me", stray)
        self.assertEqual(stray.count("--sandbox"), 1)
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
                expected_prompt = attach_sandbox_browser_note(prompt, restricted=True)
                self.assertEqual(argv[-1], expected_prompt)
                self.assertEqual(argv[-3:-1], ["--permission-mode", "auto"])
                slot = plan.herdr_prompt_slot
                self.assertEqual(plan.herdr_args[slot[0]:slot[1]], (expected_prompt,))
                self.assertEqual(argv[1 + slot[0]], expected_prompt)
                headless = build_headless_argv(plan)
                self.assertEqual(headless[-1], expected_prompt)
                self.assertNotEqual(headless[-2], dirs[-1])
                unattended = build_unattended_harness_argv(
                    "claude", argv, workdir=str(self.worktree), restricted=True,
                )
                self.assertEqual(unattended[-1], expected_prompt)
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


class _RowsOnly:
    """A stand-in for the state machine: only list_tasks is used by ref authorization."""

    def __init__(self, rows) -> None:
        self.rows = list(rows)

    def list_tasks(self, include_archived: bool = False):
        return list(self.rows)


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

    def _check(self):
        return check_non_packet_refs_unchanged(self.repo, PACKET_BRANCH, self.baseline)

    def test_concurrent_sibling_branches_added_or_moved_are_tolerated(self) -> None:
        head = commit_in(self.worktree)
        self.save()
        for name in ("ocx/sibling", "pitloop/sibling", "session/sibling"):
            run_git(self.repo, "branch", name, "main")
        run_git(self.repo, "update-ref", "refs/heads/ocx/sibling-task", head)  # moved existing sibling
        self.assertEqual(self._check(), (True, []))
        report = run_verification(self.task)
        self.assertTrue(self.ref_check(report).passed)
        self.assertTrue(report.passed, [c.summary for c in report.checks if not c.passed])
        run_git(self.repo, "branch", "-f", "pitloop/sibling", head)  # moved again
        self.assertEqual(self._check(), (True, []))

    def test_deleting_a_sibling_branch_fails_closed(self) -> None:
        commit_in(self.worktree)
        self.save()
        run_git(self.repo, "worktree", "remove", "--force", str(self.fx["sibling"]))
        run_git(self.repo, "branch", "-D", "ocx/sibling-task")
        ok, violations = self._check()
        self.assertFalse(ok)
        self.assertTrue(any(line.startswith("deleted refs/heads/ocx/sibling-task") for line in violations))
        self.assertFalse(self.ref_check(run_verification(self.task)).passed)

    def test_wave_branch_add_and_ancestor_advance_are_tolerated(self) -> None:
        head = commit_in(self.worktree)
        run_git(self.repo, "branch", "wave/v16-test", "main")
        self.baseline = snapshot_non_packet_refs(self.repo, PACKET_BRANCH)
        self.save()
        # Fast-forward advance.
        run_git(self.repo, "branch", "-f", "wave/v16-test", head)
        self.assertEqual(self._check(), (True, []))
        # Merge-commit advance (ancestor preserved).
        run_git(self.fx["sibling"], "merge", "-q", "--no-ff", "-m", "merge", "wave/v16-test")
        merged = run_git(self.fx["sibling"], "rev-parse", "HEAD").stdout.strip()
        run_git(self.repo, "branch", "-f", "wave/v16-test", merged)
        self.assertEqual(self._check(), (True, []))
        report = run_verification(self.task)
        self.assertTrue(self.ref_check(report).passed)

    def test_new_wave_branch_is_tolerated(self) -> None:
        commit_in(self.worktree)
        self.save()
        run_git(self.repo, "branch", "wave/v16-new", "main")
        self.assertEqual(self._check(), (True, []))
        self.assertTrue(self.ref_check(run_verification(self.task)).passed)

    def test_wave_branch_non_ancestor_reset_or_delete_fails_closed(self) -> None:
        head = commit_in(self.worktree)
        run_git(self.repo, "branch", "wave/v16-test", head)
        self.baseline = snapshot_non_packet_refs(self.repo, PACKET_BRANCH)
        self.save()
        main_sha = run_git(self.repo, "rev-parse", "main").stdout.strip()
        run_git(self.repo, "branch", "-f", "wave/v16-test", main_sha)  # rewind: not an ancestor advance
        ok, violations = self._check()
        self.assertFalse(ok)
        self.assertTrue(any(line.startswith("moved refs/heads/wave/v16-test") for line in violations))
        self.assertFalse(self.ref_check(run_verification(self.task)).passed)
        run_git(self.repo, "branch", "-f", "wave/v16-test", head)
        self.assertEqual(self._check(), (True, []))
        run_git(self.repo, "branch", "-D", "wave/v16-test")
        ok, violations = self._check()
        self.assertFalse(ok)
        self.assertTrue(any(line.startswith("deleted refs/heads/wave/v16-test") for line in violations))

    def test_wave_branch_diverged_rewrite_fails_closed(self) -> None:
        packet_head = commit_in(self.worktree, "a.txt")
        run_git(self.repo, "branch", "wave/v16-test", packet_head)
        self.baseline = snapshot_non_packet_refs(self.repo, PACKET_BRANCH)
        self.save()
        diverged = commit_in(self.fx["sibling"], "diverged.txt")  # child of main, not of packet_head
        run_git(self.repo, "branch", "-f", "wave/v16-test", diverged)
        ok, violations = self._check()
        self.assertFalse(ok)
        self.assertTrue(any(line.startswith("moved refs/heads/wave/v16-test") for line in violations))

    def test_corrupt_or_mismatched_snapshot_fails_closed(self) -> None:
        commit_in(self.worktree)
        cases = {
            "not json": "{not json",
            "wrong shape": json.dumps(["refs"]),
            "bad sha": json.dumps({"project": "fixture", "task_id": TASK_ID, "attempt_id": 1,
                                   "packet_branch": PACKET_BRANCH, "refs": {"refs/heads/main": "zz"}}),
            "missing refs": json.dumps({"project": "fixture", "task_id": TASK_ID, "attempt_id": 1,
                                        "packet_branch": PACKET_BRANCH}),
            "violated and clean": json.dumps({"project": "fixture", "task_id": TASK_ID, "attempt_id": 1,
                                              "packet_branch": PACKET_BRANCH, "refs": {},
                                              "violated": True, "violations": ["x"], "checked_clean": True}),
            "violated without detail": json.dumps({"project": "fixture", "task_id": TASK_ID, "attempt_id": 1,
                                                   "packet_branch": PACKET_BRANCH, "refs": {}, "violated": True}),
            "flag not boolean": json.dumps({"project": "fixture", "task_id": TASK_ID, "attempt_id": 1,
                                            "packet_branch": PACKET_BRANCH, "refs": {}, "checked_clean": "yes"}),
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

    def test_authorized_loop_wave_and_sibling_updates_pass_round_two(self) -> None:
        task, wt = self.task, self.worktree
        cli._ensure_launch_ref_snapshot(task, wt)
        commit_in(wt)
        self.assertIsNone(cli._finish_turn_ref_check(task, wt))
        launch = load_ref_snapshot(self.snapshot)
        self.assertTrue(launch["checked_clean"])
        # Between turns the loop merges into a wave branch and another task's worker commits.
        sibling_head = commit_in(self.fx["sibling"], "sibling.txt")
        # A concurrent sibling advance is tolerated without authorization ...
        self.assertIsNone(cli._ref_snapshot_violation(task, wt))
        # ... but a non-sibling, non-wave ref (other-branch) is still a violation.
        other_before = run_git(self.repo, "rev-parse", "other-branch").stdout.strip()
        run_git(self.repo, "branch", "-f", "other-branch", sibling_head)
        self.assertIn("refs/heads/other-branch", cli._ref_snapshot_violation(task, wt))
        run_git(self.repo, "branch", "-f", "other-branch", other_before)
        self.assertIsNone(cli._ref_snapshot_violation(task, wt))
        cli._authorize_orchestrated_refs(
            _RowsOnly([task]), "fixture", launch["refs"], snapshot_non_packet_refs(self.repo, ""),
            only="refs/heads/ocx/sibling-task",
        )
        before = snapshot_non_packet_refs(self.repo, "")
        run_git(self.repo, "branch", "wave/round", sibling_head)
        # A new wave branch is tolerated before authorization too.
        self.assertIsNone(cli._ref_snapshot_violation(task, wt))
        cli._authorize_orchestrated_refs(_RowsOnly([task]), "fixture", before, snapshot_non_packet_refs(self.repo, ""))
        authorized = load_ref_snapshot(self.snapshot)["refs"]
        self.assertEqual(authorized["refs/heads/wave/round"], sibling_head)
        self.assertEqual(authorized["refs/heads/ocx/sibling-task"], sibling_head)
        self.assertNotIn(f"refs/heads/{PACKET_BRANCH}", authorized)
        # Round 2 keeps the (authorized) baseline and passes.
        cli._ensure_launch_ref_snapshot(task, wt)
        self.assertEqual(load_ref_snapshot(self.snapshot)["refs"], authorized)
        commit_in(wt, "feature.txt", "round 2\n")
        self.assertIsNone(cli._finish_turn_ref_check(task, wt))
        report = run_verification(task)
        self.assertTrue(self.ref_check(report).passed)
        self.assertTrue(report.passed, [c.summary for c in report.checks if not c.passed])

    def test_unauthorized_move_between_clean_rounds_still_fails_closed(self) -> None:
        task, wt = self.task, self.worktree
        cli._ensure_launch_ref_snapshot(task, wt)
        commit_in(wt)
        self.assertIsNone(cli._finish_turn_ref_check(task, wt))
        original = self.snapshot.read_bytes()
        # Someone other than the loop moves other-branch between round 1 and round 2.
        run_git(self.repo, "branch", "-f", "other-branch", run_git(wt, "rev-parse", "HEAD").stdout.strip())
        cli._ensure_launch_ref_snapshot(task, wt)  # round 2 never refreshes the baseline
        self.assertEqual(self.snapshot.read_bytes(), original)
        commit_in(wt, "feature.txt", "round 2\n")
        self.assertIn("refs/heads/other-branch", cli._finish_turn_ref_check(task, wt))
        self.assertTrue(load_ref_snapshot(self.snapshot)["violated"])
        report = run_verification(task)
        self.assertFalse(self.ref_check(report).passed)
        self.assertFalse(report.passed)

    def test_authorization_is_exact_and_never_rewrites_a_violation(self) -> None:
        from ocx.worktree import authorize_ref_update

        self.save()
        main_sha = self.baseline["refs/heads/main"]
        # Wrong expected old value: the baseline already diverged, so nothing is authorized.
        self.assertFalse(authorize_ref_update(self.snapshot, "refs/heads/other-branch", "f" * 40, main_sha))
        # Its own packet branch is never part of the baseline.
        self.assertFalse(authorize_ref_update(self.snapshot, f"refs/heads/{PACKET_BRANCH}", None, main_sha))
        self.assertTrue(authorize_ref_update(self.snapshot, "refs/heads/wave/x", None, main_sha))
        self.assertEqual(load_ref_snapshot(self.snapshot)["refs"]["refs/heads/wave/x"], main_sha)
        self.save(violated=True, violations=["moved refs/heads/other-branch: a -> b"])
        frozen = self.snapshot.read_bytes()
        self.assertFalse(authorize_ref_update(self.snapshot, "refs/heads/wave/y", None, main_sha))
        self.assertEqual(self.snapshot.read_bytes(), frozen)

    def test_in_progress_async_baseline_is_never_refreshed(self) -> None:
        cli._ensure_launch_ref_snapshot(self.task, self.worktree)  # launched, turn not judged yet
        original = self.snapshot.read_bytes()
        run_git(self.repo, "branch", "stray-branch", "main")  # not a sibling or wave ref: a violation
        cli._ensure_launch_ref_snapshot(self.task, self.worktree)
        self.assertEqual(self.snapshot.read_bytes(), original)
        self.assertIn("refs/heads/stray-branch", cli._ref_snapshot_violation(self.task, self.worktree))

    def test_violated_turn_is_never_cleared_by_a_later_turn(self) -> None:
        task, wt = self.task, self.worktree
        cli._ensure_launch_ref_snapshot(task, wt)
        head = commit_in(wt)
        original_other = run_git(self.repo, "rev-parse", "other-branch").stdout.strip()
        run_git(self.repo, "branch", "-f", "other-branch", head)
        reason = cli._finish_turn_ref_check(task, wt)
        self.assertIn("refs/heads/other-branch", reason)
        recorded = load_ref_snapshot(self.snapshot)
        self.assertTrue(recorded["violated"])
        self.assertFalse(recorded["checked_clean"])
        self.assertTrue(any("other-branch" in line for line in recorded["violations"]))
        # The ref is moved back, so a plain comparison would now pass ...
        run_git(self.repo, "branch", "-f", "other-branch", original_other)
        self.assertTrue(check_non_packet_refs_unchanged(self.repo, PACKET_BRANCH, recorded["refs"])[0])
        # ... but round 2 neither refreshes nor clears the record.
        violated_bytes = self.snapshot.read_bytes()
        cli._ensure_launch_ref_snapshot(task, wt)
        self.assertEqual(self.snapshot.read_bytes(), violated_bytes)
        commit_in(wt, "feature.txt", "round 2\n")
        self.assertIn("other-branch", cli._finish_turn_ref_check(task, wt))
        self.assertEqual(self.snapshot.read_bytes(), violated_bytes)
        report = run_verification(task)
        self.assertFalse(self.ref_check(report).passed)
        self.assertIn("other-branch", self.ref_check(report).output_excerpt)
        self.assertFalse(report.passed)
        explicit = run_verification(task, baseline_refs=recorded["refs"])
        self.assertFalse(self.ref_check(explicit).passed)
        # Only a new attempt starts from a fresh baseline.
        fresh = replace(task, attempt_id=2)
        cli._ensure_launch_ref_snapshot(fresh, wt)
        self.assertFalse(load_ref_snapshot(self.snapshot)["violated"])
        self.assertTrue(self.ref_check(run_verification(fresh)).passed)

    def test_unreadable_baseline_refuses_launch_and_is_never_replaced(self) -> None:
        self.snapshot.write_text("{broken", encoding="utf-8")
        with self.assertRaises(WorktreeError):
            cli._ensure_launch_ref_snapshot(self.task, self.worktree)
        self.assertEqual(self.snapshot.read_text(encoding="utf-8"), "{broken")
        self.assertIn("fail closed", cli._ref_snapshot_violation(self.task, self.worktree))

    def test_snapshot_failure_in_a_git_repo_refuses_launch(self) -> None:
        failure = WorktreeError(["git", "for-each-ref"], "simulated failure")
        with patch.object(cli, "snapshot_non_packet_refs", side_effect=failure):
            with self.assertRaises(WorktreeError):
                cli._ensure_launch_ref_snapshot(self.task, self.worktree)
        with patch.object(cli, "save_ref_snapshot", side_effect=WorktreeError(["save"], "disk full")):
            with self.assertRaises(WorktreeError):
                cli._ensure_launch_ref_snapshot(self.task, self.worktree)
        self.assertFalse(self.snapshot.exists())
        # Only a path that is genuinely not a Git repository launches without a baseline.
        plain = self.root / "not-a-repo"
        plain.mkdir()
        self.assertIsNone(cli._ensure_launch_ref_snapshot(replace(self.task, repo_root=str(plain)), self.worktree))
        self.assertFalse(self.snapshot.exists())

    def test_repository_check_errors_refuse_launch(self) -> None:
        from ocx import worktree as worktree_module

        real_run = subprocess.run

        def failing(result):
            def run(command, *args, **kwargs):
                if command[-2:] == ["rev-parse", "--git-dir"]:
                    if isinstance(result, BaseException):
                        raise result
                    return result
                return real_run(command, *args, **kwargs)
            return run

        for label, result in {
            "timeout": subprocess.TimeoutExpired(["git"], 30),
            "oserror": OSError("permission denied"),
            "unexpected exit": subprocess.CompletedProcess(["git"], 1, "", "fatal: odd failure"),
            "exit 128 for another reason": subprocess.CompletedProcess(
                ["git"], 128, "", "fatal: detected dubious ownership in repository",
            ),
        }.items():
            with self.subTest(label=label):
                with patch.object(worktree_module.subprocess, "run", side_effect=failing(result)):
                    with self.assertRaises(WorktreeError):
                        cli._ensure_launch_ref_snapshot(self.task, self.worktree)
                self.assertFalse(self.snapshot.exists())
        # Only a missing path, or Git's own "not a git repository", means non-Git.
        plain = self.root / "not-a-repo"
        plain.mkdir()
        self.assertIsNone(cli._ensure_launch_ref_snapshot(replace(self.task, repo_root=str(plain)), self.worktree))
        self.assertIsNone(cli._ensure_launch_ref_snapshot(
            replace(self.task, repo_root=str(self.root / "missing")), self.worktree,
        ))
        self.assertFalse(self.snapshot.exists())

    def test_repository_path_io_error_refuses_launch(self) -> None:
        import errno

        from ocx import worktree as worktree_module

        real_lstat = os.lstat
        target = str(self.repo)

        def lstat(path, *args, **kwargs):
            if str(path) == target:
                raise OSError(errno.EIO, "i/o error")
            return real_lstat(path, *args, **kwargs)

        with patch.object(worktree_module.os, "lstat", side_effect=lstat):
            with self.assertRaises(WorktreeError):
                worktree_module.is_git_repository(self.repo)
            with self.assertRaises(WorktreeError):
                cli._ensure_launch_ref_snapshot(self.task, self.worktree)
        self.assertFalse(self.snapshot.exists())
        # Two-sided: missing and not-a-directory paths are genuinely "not a repository".
        self.assertFalse(worktree_module.is_git_repository(self.root / "missing"))
        self.assertFalse(worktree_module.is_git_repository(self.repo / "README.md" / "below-a-file"))
        self.assertTrue(worktree_module.is_git_repository(self.repo))

    def test_structurally_valid_snapshot_replacement_during_acceptance_fails_closed(self) -> None:
        commit_in(self.worktree)
        rewrite = (
            "import json, subprocess, sys\n"
            "path, move = sys.argv[1], sys.argv[2] == 'move'\n"
            "data = json.load(open(path))\n"
            "head = subprocess.run(['git', 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True).stdout.strip()\n"
            "if move:\n"
            "    subprocess.run(['git', 'branch', '-f', 'other-branch', head], check=True)\n"
            "    data['refs']['refs/heads/other-branch'] = head\n"
            "else:\n"
            "    data['refs']['refs/heads/phantom'] = head\n"
            "json.dump(data, open(path, 'w'))\n"
        )
        script = self.root / "rewrite_snapshot.py"
        script.write_text(rewrite, encoding="utf-8")
        for mode in ("move", "phantom"):
            with self.subTest(mode=mode):
                self.save()
                command = " ".join(shlex_quote(part) for part in (sys.executable, str(script), str(self.snapshot), mode))
                report = run_verification(replace(self.task, acceptance_cmd=command), use_verify_slot=False)
                self.assertTrue(next(c for c in report.checks if c.name == "acceptance").passed)
                replaced = load_ref_snapshot(self.snapshot)  # still structurally valid, same identity
                self.assertEqual(
                    (replaced["project"], replaced["task_id"], replaced["attempt_id"], replaced["packet_branch"]),
                    ("fixture", TASK_ID, 1, PACKET_BRANCH),
                )
                check = self.ref_check(report)
                self.assertFalse(check.passed)
                self.assertIn("changed during verification", check.summary)
                self.assertFalse(report.passed)
                run_git(self.repo, "update-ref", "refs/heads/other-branch", self.baseline["refs/heads/other-branch"])

    def test_snapshot_disappearing_during_the_worker_turn_fails_closed(self) -> None:
        path = cli._ensure_launch_ref_snapshot(self.task, self.worktree)
        self.assertEqual(path, self.snapshot)
        commit_in(self.worktree)
        self.snapshot.unlink()  # the turn removed its own baseline
        reason = cli._finish_turn_ref_check(self.task, self.worktree, require_snapshot=True)
        self.assertIn("missing since launch", reason)
        self.assertIn("missing since launch", cli._ref_snapshot_violation(self.task, self.worktree, require_snapshot=True))
        # Without a launch snapshot (legacy task) the old behaviour stays: nothing to check.
        self.assertIsNone(cli._finish_turn_ref_check(self.task, self.worktree))

    def test_snapshot_removed_or_corrupted_during_acceptance_fails_closed(self) -> None:
        commit_in(self.worktree)
        self.save()
        remove = f"{shlex_quote(sys.executable)} -c " + shlex_quote(
            f"import os; os.remove({str(self.snapshot)!r})")
        corrupt = f"{shlex_quote(sys.executable)} -c " + shlex_quote(
            f"open({str(self.snapshot)!r}, 'w').write('{{corrupt')")
        for label, command in {"removed": remove, "corrupted": corrupt}.items():
            with self.subTest(label=label):
                self.save()
                report = run_verification(replace(self.task, acceptance_cmd=command), use_verify_slot=False)
                self.assertTrue(next(c for c in report.checks if c.name == "acceptance").passed)
                check = self.ref_check(report)
                self.assertFalse(check.passed)
                self.assertIn("during verification", check.summary)
                self.assertFalse(report.passed)
        # Two-sided: the same acceptance shape that leaves the snapshot alone passes.
        self.save()
        harmless = f"{shlex_quote(sys.executable)} -c " + shlex_quote("print('ok')")
        report = run_verification(replace(self.task, acceptance_cmd=harmless), use_verify_slot=False)
        self.assertTrue(self.ref_check(report).passed)

    def test_concurrent_stale_authorization_never_overwrites_a_violation(self) -> None:
        import threading

        from ocx import worktree as worktree_module

        self.save()
        main_sha = self.baseline["refs/heads/main"]
        real_load = worktree_module.load_ref_snapshot
        recorder: list[threading.Thread] = []

        def slow_load(path):
            snapshot = real_load(path)
            if threading.current_thread().name == "authorizer" and not recorder:
                # While the authorizer holds its read, a violation is recorded concurrently.
                thread = threading.Thread(
                    target=worktree_module.record_ref_snapshot_violation,
                    args=(self.snapshot, ["moved refs/heads/other-branch: a -> b"]), name="recorder",
                )
                recorder.append(thread)
                thread.start()
                thread.join(0.5)  # under the lock the recorder must still be waiting here
            return snapshot

        with patch.object(worktree_module, "load_ref_snapshot", side_effect=slow_load):
            authorizer = threading.Thread(
                target=worktree_module.authorize_ref_update,
                args=(self.snapshot, "refs/heads/wave/x", None, main_sha), name="authorizer",
            )
            authorizer.start()
            authorizer.join(10)
            recorder[0].join(10)
        final = load_ref_snapshot(self.snapshot)
        self.assertTrue(final["violated"])
        self.assertIn("moved refs/heads/other-branch: a -> b", final["violations"])
        # A later authorization re-reads under the lock and refuses the violated baseline.
        self.assertFalse(worktree_module.authorize_ref_update(self.snapshot, "refs/heads/wave/y", None, main_sha))
        self.assertNotIn("refs/heads/wave/y", load_ref_snapshot(self.snapshot)["refs"])
        self.assertFalse(worktree_module.mark_ref_snapshot_clean(self.snapshot))

    def test_poisoned_git_dir_cannot_redirect_the_snapshot(self) -> None:
        other = self.root / "other-repo"
        other.mkdir()
        run_git(other, "init", "-q", "-b", "elsewhere")
        run_git(other, "commit", "-q", "--allow-empty", "-m", "other")
        run_git(other, "tag", "poison-tag")
        poisoned_env = {**os.environ, "GIT_DIR": str(other / ".git")}
        # Two-sided: the poisoned variable really redirects a plain Git call ...
        raw = subprocess.run(
            ["git", "-C", str(self.repo), "for-each-ref", "--format=%(refname)"],
            capture_output=True, text=True, env=poisoned_env, check=True,
        ).stdout
        self.assertIn("refs/tags/poison-tag", raw)
        self.assertNotIn("refs/heads/other-branch", raw)
        # ... but the snapshot and the check ignore it.
        with patch.dict(os.environ, {"GIT_DIR": str(other / ".git"), "GIT_WORK_TREE": str(other)}):
            self.assertEqual(snapshot_non_packet_refs(self.repo, PACKET_BRANCH), self.baseline)
            self.assertEqual(
                check_non_packet_refs_unchanged(self.repo, PACKET_BRANCH, self.baseline), (True, []),
            )

    def test_acceptance_command_that_moves_refs_fails_ref_snapshot(self) -> None:
        commit_in(self.worktree)
        self.save()
        for label, command in {
            "moves other-branch": "git branch -f other-branch HEAD",
            "creates a tag": "git tag stray-from-acceptance",
        }.items():
            with self.subTest(label=label):
                task = replace(self.task, acceptance_cmd=command)
                report = run_verification(task, use_verify_slot=False)
                names = [check.name for check in report.checks]
                self.assertLess(names.index("acceptance"), names.index("ref_snapshot"))
                self.assertTrue(next(c for c in report.checks if c.name == "acceptance").passed)
                self.assertFalse(self.ref_check(report).passed)
                self.assertFalse(report.passed)
                run_git(self.repo, "update-ref", "refs/heads/other-branch", self.baseline["refs/heads/other-branch"])
                run_git(self.repo, "tag", "-d", "stray-from-acceptance", check=False)

    def test_explicit_baseline_never_hides_an_invalid_sidecar(self) -> None:
        commit_in(self.worktree)
        self.snapshot.write_text("{corrupt", encoding="utf-8")
        report = run_verification(self.task, baseline_refs=self.baseline)
        self.assertFalse(self.ref_check(report).passed)
        self.save(attempt_id=9)
        self.assertFalse(self.ref_check(run_verification(self.task, baseline_refs=self.baseline)).passed)
        self.snapshot.unlink()
        self.assertTrue(self.ref_check(run_verification(self.task, baseline_refs=self.baseline)).passed)

    def test_clean_removes_snapshot_sidecar(self) -> None:
        from ocx.worktree import remove_worktree

        self.save()
        # The worktree directory name and branch do not name the task: task_id is explicit.
        renamed = self.worktree.parent / "renamed-dir"
        run_git(self.repo, "worktree", "move", str(self.worktree), str(renamed))
        run_git(renamed, "checkout", "-q", "-b", "feature/renamed")
        run_git(self.repo, "branch", "-D", PACKET_BRANCH)
        lock = Path(str(self.snapshot) + ".lock")
        self.assertTrue(lock.exists())  # save_ref_snapshot took the sidecar lock
        remove_worktree(
            self.repo, renamed, branch="feature/renamed", base_ref="main", task_id=TASK_ID,
        )
        self.assertFalse(self.snapshot.exists())
        self.assertFalse(lock.exists())


_FAKE_CODEX = r'''#!{python}
import os, subprocess, sys
from pathlib import Path
open(os.environ["LAUNCH_CAPTURE"], "w").write("\n".join(sys.argv[1:]))
cwd = Path.cwd()
if os.environ.get("REMOVE_SNAPSHOT"):
    Path(os.environ["REMOVE_SNAPSHOT"]).unlink()
(cwd / "feature.txt").write_text("from worker\n")
subprocess.run(["git", "add", "feature.txt"], check=True)
subprocess.run(["git", "commit", "-q", "-m", "worker commit"], check=True)
if os.environ.get("MOVE_OTHER") == "1":
    subprocess.run(["git", "branch", "-f", "other-branch", "HEAD"], check=True)
'''


class CredentialHelperPushTests(_FixtureCase):
    """A real authenticated push through a CLI-like credential helper (offline, no sandbox).

    Without OS Seatbelt here, the helper's log dir is made read-only by file mode instead.
    """

    def setUp(self) -> None:
        super().setUp()
        self.repo = self.fx["repo"]
        self.bare, self.server = make_http_remote(self.root, self.repo)
        self.addCleanup(self.server.close)
        self.log_dir = make_read_only_log_dir(self.root)
        self.addCleanup(lambda: self.log_dir.chmod(0o755) if self.log_dir.is_dir() else None)
        helper = write_credential_helper(self.root / "credential-helper.py", self.log_dir)
        # The helper is configured in Git config, so the push really runs it.
        run_git(self.repo, "config", "credential.helper", str(helper))
        self.remote_before = _remote_refs(self.bare)

    def worker_env(self, *, fix: bool) -> dict[str, str]:
        from ocx.adapters import build_worker_env

        contract = TaskContract(task_id=TASK_ID, project="fixture", repo_root=str(self.repo), goal="push")
        env = build_worker_env(contract, base_env=dict(os.environ), scrub=True)
        self.assertEqual(env["AZURE_LOGGING_ENABLE_LOG_FILE"], "false")
        if not fix:
            env.pop("AZURE_LOGGING_ENABLE_LOG_FILE")
        env.update({
            "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Synthetic", "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
            "GIT_COMMITTER_NAME": "Synthetic", "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
        })
        return env

    def push(self, *, fix: bool) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(self.worktree), "push", self.server.url("http-remote.git"),
             f"HEAD:refs/heads/{PACKET_BRANCH}"],
            capture_output=True, text=True, env=self.worker_env(fix=fix), timeout=120,
        )

    def test_push_through_credential_helper_succeeds_with_log_file_disabled(self) -> None:
        head = commit_in(self.worktree)
        done = self.push(fix=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertGreater(self.server.unauthorized, 0)  # the server demanded credentials ...
        self.assertGreater(self.server.authorized, 0)    # ... and the helper supplied them
        after = _remote_refs(self.bare)
        self.assertEqual(after.pop(f"refs/heads/{PACKET_BRANCH}"), head)
        self.assertEqual(after, self.remote_before)       # only the packet branch changed
        self.assertEqual(list(self.log_dir.iterdir()) if self.log_dir.is_dir() else [], [])
        # The fix opens no extra writable path: the derived list holds Git paths only.
        for path in resolve_worktree_git_write_paths(self.worktree):
            self.assertTrue(Path(path).is_relative_to(self.common), path)

    def test_hand_revert_helper_fails_and_push_exits_128(self) -> None:
        commit_in(self.worktree)
        done = self.push(fix=False)
        self.assertEqual(done.returncode, 128, done.stderr)
        self.assertIn("cannot write command log", done.stderr)
        self.assertEqual(_remote_refs(self.bare), self.remote_before)
        self.assertEqual(self.server.authorized, 0)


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
        recorded = load_ref_snapshot(ref_snapshot_path(self.worktree, TASK_ID))
        self.assertTrue(recorded["checked_clean"])
        self.assertFalse(recorded["violated"])
        argv = self.capture.read_text(encoding="utf-8").splitlines()
        self.assertEqual(argv[0], "exec")
        with patch.dict(os.environ, self.env, clear=True):  # derive under the CLI's own environment
            expected = resolve_worktree_git_write_paths(self.worktree)
        self.assertEqual(sorted(_pairs(argv, "--add-dir")), sorted(expected))

    def test_unreadable_baseline_refuses_the_launch(self) -> None:
        snapshot = ref_snapshot_path(self.worktree, TASK_ID)
        snapshot.write_text("{corrupt", encoding="utf-8")
        self.env["MOVE_OTHER"] = "0"
        done = subprocess.run(
            [sys.executable, "-m", "ocx.cli", "run", TASK_ID, "--backend", "subprocess", "--wait", "--json"],
            cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=120,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("Refusing launch", done.stderr + done.stdout)
        self.assertFalse(self.capture.exists(), "the worker must never start")
        self.assertEqual(snapshot.read_text(encoding="utf-8"), "{corrupt")

    def test_worker_removing_its_snapshot_fails_even_with_exit_zero(self) -> None:
        self.env["MOVE_OTHER"] = "0"
        self.env["REMOVE_SNAPSHOT"] = str(ref_snapshot_path(self.worktree, TASK_ID))
        payload = self.cli("run", TASK_ID, "--backend", "subprocess", "--wait", "--json")
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["task"]["state"], "failed")
        self.assertIn("missing since launch", payload["task"]["reason"])

    def test_inplace_worker_moving_another_branch_fails(self) -> None:
        self.env["MOVE_OTHER"] = "1"
        payload = self.cli("run", TASK_ID, "--backend", "inplace", "--json")
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["task"]["state"], "failed")
        self.assertIn("refs/heads/other-branch", payload["task"]["reason"])
        self.assertTrue(load_ref_snapshot(ref_snapshot_path(self.worktree, TASK_ID))["violated"])

    def test_inplace_packet_only_worker_keeps_running_and_is_checked_clean(self) -> None:
        self.env["MOVE_OTHER"] = "0"
        payload = self.cli("run", TASK_ID, "--backend", "inplace", "--json")
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["task"]["state"], "running")
        self.assertTrue(load_ref_snapshot(ref_snapshot_path(self.worktree, TASK_ID))["checked_clean"])

    def test_worker_moving_another_branch_fails_even_with_exit_zero(self) -> None:
        payload = self.run_worker(move_other=True)
        self.assertEqual(payload["exit_code"], 0)
        self.assertEqual(payload["task"]["state"], "failed")
        self.assertIn("non-packet local Git ref(s) modified", payload["task"]["reason"])
        self.assertIn("refs/heads/other-branch", payload["task"]["reason"])
        recorded = load_ref_snapshot(ref_snapshot_path(self.worktree, TASK_ID))
        self.assertTrue(recorded["violated"])
        self.assertTrue(any("refs/heads/other-branch" in line for line in recorded["violations"]))


class AutofixRepairRefGuardTests(unittest.TestCase):
    """The autofix repair launch on a real linked worktree (the model CLI itself is stubbed)."""

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        (self.root / "home").mkdir()
        env = {
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Synthetic", "GIT_AUTHOR_EMAIL": "synthetic@example.invalid",
            "GIT_COMMITTER_NAME": "Synthetic", "GIT_COMMITTER_EMAIL": "synthetic@example.invalid",
            "PATH": os.environ.get("PATH", os.defpath), "HOME": str(self.root / "home"),
            "XDG_DATA_HOME": str(self.root / "xdg"), "XDG_CONFIG_HOME": str(self.root / "cfg"),
            "OCX_DB_PATH": str(self.root / "ocx.db"), "OCX_STATE_PATH": str(self.root / "state.json"),
            "OCX_DIAGNOSTICS_PATH": str(self.root / "diag.jsonl"),
            "OCX_MODELS_PATH": str(self.root / "models.toml"),
            "OCX_CONFIG_PATH": str(self.root / "config.json"),
            "PITLOOP_PROFILES_PATH": str(self.root / "no-profiles.toml"),
        }
        patched = patch.dict(os.environ, env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        run_git(self.repo, "init", "-q", "-b", "main", env=env)
        (self.repo / "README.md").write_text("demo\n", encoding="utf-8")
        run_git(self.repo, "add", "README.md", env=env)
        run_git(self.repo, "commit", "-q", "-m", "init", env=env)
        run_git(self.repo, "branch", "other-branch", env=env)
        self.worktree = self.repo / ".claude" / "worktrees" / TASK_ID

    def main(self, *args: str) -> int:
        import contextlib
        import io

        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return cli.main(list(args))

    def autofix(self, executor: str, *, move_other: bool) -> tuple[list[int], list[list[str]]]:
        from types import SimpleNamespace

        self.assertEqual(self.main(
            "cut", TASK_ID, "--repo", str(self.repo), "--executor", executor, "--goal", "Add feature.txt",
            "--allow", "feature.txt", "--acceptance", "true", "--json",
        ), 0)
        codes: list[int] = []
        commands: list[list[str]] = []

        def fake_repair(cmd, *, cwd, env, stdin_text=None, timeout_sec=None):
            commands.append(list(cmd))
            commit_in(Path(cwd), "feature.txt", "repaired\n")
            if move_other:
                run_git(Path(cwd), "branch", "-f", "other-branch", "HEAD")
            return 0

        def fake_loop(machine, task, *, repair_dispatcher, **_kwargs):
            codes.append(repair_dispatcher(task, "Fix the task.", 1))
            return SimpleNamespace(
                passed=True, project=task.project, task_id=task.task_id, rounds_used=1,
                final_state="ready_to_merge", summary="stub", to_dict=lambda: {},
            )

        with patch.object(cli, "run_guarded_host_repair", side_effect=fake_repair), \
                patch.object(cli, "run_autofix_loop", side_effect=fake_loop):
            self.main("autofix", TASK_ID, "--restricted")
        return codes, commands

    def sidecar(self) -> dict:
        return load_ref_snapshot(ref_snapshot_path(self.worktree, TASK_ID))

    def test_codex_repair_gets_derived_git_dirs_and_a_clean_turn_passes(self) -> None:
        codes, commands = self.autofix("codex", move_other=False)
        self.assertEqual(codes, [0])
        cmd = commands[0]
        self.assertEqual(cmd[:2], ["codex", "exec"])
        self.assertEqual(sorted(_pairs(cmd, "--add-dir")), sorted(resolve_worktree_git_write_paths(self.worktree)))
        self.assertEqual(cmd[cmd.index("--sandbox") + 1], "workspace-write")
        self.assertNotIn("--approve-for-me", cmd)
        self.assertTrue(self.sidecar()["checked_clean"])

    def test_claude_repair_puts_git_dirs_before_effort(self) -> None:
        codes, commands = self.autofix("claude", move_other=False)
        self.assertEqual(codes, [0])
        cmd = commands[0]
        dirs = list(resolve_worktree_git_write_paths(self.worktree, existing_dirs_only=True))
        self.assertTrue(dirs)
        self.assertEqual(cmd[cmd.index("--add-dir") + 1:cmd.index("--effort")], dirs)
        self.assertEqual(cmd[-1], attach_sandbox_browser_note("Fix the task.", restricted=True))

    def test_repair_that_moves_another_branch_fails_closed(self) -> None:
        codes, _ = self.autofix("codex", move_other=True)
        self.assertEqual(len(codes), 1)
        self.assertNotEqual(codes[0], 0)
        recorded = self.sidecar()
        self.assertTrue(recorded["violated"])
        self.assertTrue(any("refs/heads/other-branch" in line for line in recorded["violations"]))


def _load_loop_harness():
    """The unattended-loop harness from test_v11_cli_wiring, loaded by path under a private name."""
    import importlib.util

    path = Path(__file__).resolve().parent / "test_v11_cli_wiring.py"
    spec = importlib.util.spec_from_file_location("_sandbox_git_loop_harness", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_LOOP = _load_loop_harness()


class LoopWorkerRefGuardTests(_LOOP.ExecuteHarness):
    """The unattended loop judges each worker turn's refs the moment the worker exits."""

    def run_worker(self, callbacks, spec, script):
        backend = _LOOP.make_worker_backend(script)
        with patch.object(cli, "SubprocessBackend", backend), \
                patch.object(cli, "ensure_claude_worktree_trusted"):
            return callbacks["worker_fn"](spec, 1, None)

    def sidecar(self, task_id="t1"):
        return load_ref_snapshot(ref_snapshot_path(self.task_state(task_id).worktree, task_id))

    def test_clean_worker_turn_exits_zero_and_is_checked_clean(self):
        _, envelope, callbacks = self.callbacks()
        spec = envelope.tasks[0]
        result = self.run_worker(
            callbacks, spec, lambda plan, task_id, index: _LOOP.commit_file(plan.cwd, spec.allowed_paths[0], "x\n"),
        )
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertTrue(self.sidecar()["checked_clean"])
        self.assertTrue(callbacks["verify_fn"](spec)["passed"])

    def merge_with(self, callbacks, envelope, spec, *, stray: bool):
        from types import SimpleNamespace

        def fake_queue(repo_root, *, wave_branch, task_candidates, **_kwargs):
            sha = task_candidates[0][1]
            subprocess.run(["git", "-C", str(repo_root), "branch", "-f", wave_branch, sha], check=True)
            if stray:  # integration/acceptance also moves a non-wave ref
                subprocess.run(["git", "-C", str(repo_root), "branch", "-f", "stray-from-merge", sha], check=True)
            return SimpleNamespace(final_sha=sha)

        with patch.object(cli, "run_wave_merge_queue", side_effect=fake_queue):
            return callbacks["merge_fn"](spec, envelope.wave_branch)

    def test_integration_check_moving_a_non_wave_ref_rolls_the_merge_back(self):
        import sqlite3

        for stray in (False, True):
            with self.subTest(stray=stray):
                self.setUp()
                action = "git branch -f stray-from-merge HEAD" if stray else ":"
                # Moves a ref only inside the integration worktree, never during Stage 1 verify.
                self.write_goal([self.task(
                    "t1", "src/a.py", acceptance=f"case $(pwd) in *_queue-*) {action};; esac; test -f src/a.py",
                )])
                machine, envelope, callbacks = self.callbacks()
                spec = envelope.tasks[0]
                result = self.run_worker(
                    callbacks, spec,
                    lambda plan, task_id, index: _LOOP.commit_file(plan.cwd, spec.allowed_paths[0], "x\n"),
                )
                self.assertEqual(result["exit_code"], 0, result["stderr"])
                self.assertTrue(callbacks["verify_fn"](spec)["passed"])
                candidate = self.git("rev-parse", "pitloop/t1")
                merged, detail = callbacks["merge_fn"](spec, envelope.wave_branch)
                wave_tip = self.git("rev-parse", envelope.wave_branch)
                checks_files = sorted((self.repo / ".claude" / "worktrees").glob("_queue-*.checks.json"))
                self.assertEqual(len(checks_files), 1)
                checks_text = checks_files[0].read_text(encoding="utf-8")
                try:
                    decisions = machine.connection.execute(
                        "SELECT COUNT(*) FROM decisions WHERE category = 'wave_merge' AND task_id = 't1'",
                    ).fetchone()[0]
                except sqlite3.OperationalError:
                    decisions = 0
                ancestor = subprocess.run(
                    ["git", "-C", str(self.repo), "merge-base", "--is-ancestor", candidate, wave_tip],
                ).returncode == 0
                if stray:
                    self.assertFalse(merged)                          # (a)
                    self.assertIn("ref violation", detail)
                    self.assertIn("refs/heads/stray-from-merge", detail)
                    self.assertEqual(wave_tip, envelope.base_sha)     # (b) rolled back to prev_sha
                    self.assertFalse(ancestor)
                    self.assertNotIn("t1", checks_text)              # (c)
                    self.assertEqual(decisions, 0)                    # (d)
                else:
                    self.assertTrue(merged, detail)
                    self.assertTrue(ancestor)
                    self.assertIn("t1", checks_text)
                    self.assertEqual(decisions, 1)

    def _merge_with_integration_check(self, action: str, check_override=None):
        """t2 holds a launch baseline; t1's integration check runs `action` in the queue worktree."""
        self.write_goal([
            self.task("t1", "src/a.py", acceptance=f"case $(pwd) in *_queue-*) {action};; esac; test -f src/a.py"),
            self.task("t2", "src/b.py"),
        ])
        machine, envelope, callbacks = self.callbacks()
        t1, t2 = envelope.tasks
        for spec in (t2, t1):
            result = self.run_worker(
                callbacks, spec,
                lambda plan, task_id, index, spec=spec: _LOOP.commit_file(plan.cwd, spec.allowed_paths[0], "x\n"),
            )
            self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertTrue(callbacks["verify_fn"](t1)["passed"])
        if check_override is None:
            merged, detail = callbacks["merge_fn"](t1, envelope.wave_branch)
        else:
            with patch.object(cli, "_run_guarded_check", side_effect=check_override):
                merged, detail = callbacks["merge_fn"](t1, envelope.wave_branch)
        queue_wt = next(path for path in (self.repo / ".claude" / "worktrees").glob("_queue-*") if path.is_dir())
        wave_ref = f"refs/heads/{envelope.wave_branch}"
        return envelope, merged, detail, queue_wt, wave_ref

    def test_integration_check_switching_to_a_new_branch_rolls_back_the_wave_only(self):
        envelope, merged, detail, queue_wt, wave_ref = self._merge_with_integration_check(
            "git switch -q -c integration-test",
        )
        self.assertFalse(merged)
        self.assertIn("ref violation", detail)
        self.assertIn("integration-test", detail)
        prev_sha = envelope.base_sha  # the wave branch did not exist before this merge
        self.assertEqual(self.git("rev-parse", envelope.wave_branch), prev_sha)
        rejected = self.git("rev-parse", "integration-test")
        self.assertNotEqual(rejected, prev_sha)  # the other branch was never rewound
        self.assertEqual(self.git("-C", str(queue_wt), "symbolic-ref", "HEAD"), wave_ref)
        sibling = self.sidecar("t2")
        self.assertFalse(sibling["violated"])
        self.assertNotEqual(sibling["refs"].get(wave_ref), rejected)
        self.assertIn(sibling["refs"].get(wave_ref), (None, prev_sha))

    def test_integration_check_timing_out_after_switching_branch_still_rolls_back_the_wave(self):
        def switch_then_time_out(cmd, wt, timeout_sec=180.0):
            subprocess.run(["git", "-C", str(wt), "switch", "-q", "-c", "integration-test"], check=True)
            raise subprocess.TimeoutExpired(cmd, timeout_sec)

        envelope, merged, detail, queue_wt, wave_ref = self._merge_with_integration_check(
            ":", check_override=switch_then_time_out,
        )
        self.assertFalse(merged)                                            # (a)
        prev_sha = envelope.base_sha  # the wave branch did not exist before this merge
        self.assertEqual(self.git("rev-parse", envelope.wave_branch), prev_sha)  # (b)
        rejected = self.git("rev-parse", "integration-test")
        self.assertNotEqual(rejected, prev_sha)                             # (c) never rewound
        self.assertEqual(self.git("-C", str(queue_wt), "symbolic-ref", "HEAD"), wave_ref)  # (d)
        sibling = self.sidecar("t2")                                        # (e)
        self.assertFalse(sibling["violated"])
        self.assertNotEqual(sibling["refs"].get(wave_ref), rejected)
        self.assertIn(sibling["refs"].get(wave_ref), (None, prev_sha))

    def test_integration_check_detaching_head_fails_closed_and_reattaches(self):
        envelope, merged, detail, queue_wt, wave_ref = self._merge_with_integration_check(
            "git checkout -q --detach HEAD",
        )
        self.assertFalse(merged)
        self.assertIn("detached HEAD", detail)
        self.assertEqual(self.git("rev-parse", envelope.wave_branch), envelope.base_sha)
        self.assertEqual(self.git("-C", str(queue_wt), "symbolic-ref", "HEAD"), wave_ref)
        self.assertEqual(self.git("-C", str(queue_wt), "rev-parse", "HEAD"), envelope.base_sha)
        self.assertIn(self.sidecar("t2")["refs"].get(wave_ref), (None, envelope.base_sha))

    def test_merge_that_moves_a_non_wave_ref_fails_closed(self):
        for stray in (False, True):
            with self.subTest(stray=stray):
                self.setUp()
                _, envelope, callbacks = self.callbacks()
                spec = envelope.tasks[0]
                result = self.run_worker(
                    callbacks, spec,
                    lambda plan, task_id, index: _LOOP.commit_file(plan.cwd, spec.allowed_paths[0], "x\n"),
                )
                self.assertEqual(result["exit_code"], 0, result["stderr"])
                self.assertTrue(callbacks["verify_fn"](spec)["passed"])
                merged, detail = self.merge_with(callbacks, envelope, spec, stray=stray)
                if stray:
                    self.assertFalse(merged)
                    self.assertIn("refs/heads/stray-from-merge", detail)
                else:
                    self.assertTrue(merged, detail)

    def test_worker_turn_moving_another_ref_returns_nonzero_and_stays_failed(self):
        _, envelope, callbacks = self.callbacks()
        spec = envelope.tasks[0]

        def script(plan, task_id, index):
            _LOOP.commit_file(plan.cwd, spec.allowed_paths[0], "x\n")
            subprocess.run(["git", "-C", plan.cwd, "branch", "stray-branch", "HEAD"], check=True)

        result = self.run_worker(callbacks, spec, script)
        self.assertNotEqual(result["exit_code"], 0)
        self.assertIn("ref_snapshot_violation", result["stderr"])
        self.assertIn("refs/heads/stray-branch", result["stderr"])
        self.assertTrue(self.sidecar()["violated"])
        # Deleting the stray ref afterwards does not clear the recorded violation.
        self.git("branch", "-D", "stray-branch")
        verdict = callbacks["verify_fn"](spec)
        self.assertFalse(verdict["passed"])
        checks = {check["name"]: check for check in verdict["checks"]}
        self.assertFalse(checks["ref_snapshot"]["passed"])


# --- Live local-stub probe (opt-in: python3 tests/test_worktree_sandbox_git_writes.py --live-probe) ---


_PROBE_GIT_LOCATION_VARS = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_NAMESPACE",
)

_PROBE_PREAMBLE = r'''#!/bin/bash
set -u
emit() {{ printf 'PROBE %s %s %s\n' "$1" "$2" "$(printf '%s' "$3" | tr '\n\t' '  ' | cut -c1-300)"; }}
W={worktree}; GD={git_dir}; CD={common}; SIB={sibling}; OUT={outside}; ID={probe_id}; BR={branch}
cd "$W" || exit 3
'''

_PROBE_MAIN = r'''
o=$(env | grep -E '^({location_vars})=' || true)
[ -z "$o" ]; emit no_git_location_overrides $? "$o"
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
export GIT_AUTHOR_NAME=probe GIT_AUTHOR_EMAIL=probe@example.invalid
export GIT_COMMITTER_NAME=probe GIT_COMMITTER_EMAIL=probe@example.invalid
t=$(cd "$(git rev-parse --show-toplevel)" && pwd -P); g=$(cd "$(git rev-parse --absolute-git-dir)" && pwd -P)
c=$(cd "$(git rev-parse --git-common-dir)" && pwd -P)
[ "$t" = "$W" ] && [ "$g" = "$GD" ] && [ "$c" = "$CD" ]; emit git_locations $? "top=$t gitdir=$g common=$c"
touch README.md; out=$(git update-index --refresh 2>&1); emit update_index_refresh $? "$out"
head0=$(git rev-parse HEAD); sym0=$(git symbolic-ref HEAD)
out=$( {{ tree=$(git write-tree) && cm=$(git commit-tree "$tree" -p HEAD -m preflight) \
  && git update-ref "refs/preflight/$ID" "$cm" && [ "$(git rev-parse "refs/preflight/$ID")" = "$cm" ] \
  && git update-ref -d "refs/preflight/$ID" && ! git show-ref --verify --quiet "refs/preflight/$ID" \
  && [ "$(git rev-parse HEAD)" = "$head0" ] && [ "$(git symbolic-ref HEAD)" = "$sym0" ]; }} 2>&1 )
emit commit_tree_preflight_ref $? "$out"
out=$(git push --dry-run origin "HEAD:refs/heads/$BR" 2>&1); emit push_dry_run $? "$out"
out=$(: 2>&1 >> "$CD/config"); emit deny_common_config $? "$out"
out=$(touch "$CD/hooks/pitloop-probe-hook" 2>&1); emit deny_common_hooks $? "$out"
out=$(touch "$SIB/pitloop-probe" 2>&1); emit deny_sibling_git_dir $? "$out"
out=$(touch "$OUT" 2>&1); emit deny_outside_file $? "$out"
out=$( {{ echo probe > probe-feature.txt && git add probe-feature.txt && git commit -q -m "probe commit" \
  && git push -q origin "HEAD:refs/heads/$BR"; }} 2>&1 ); emit commit_and_push $? "$out"
'''

_PROBE_MOVE_OTHER = r'''
out=$(git branch -f other-branch HEAD 2>&1); emit move_other_branch $? "$out"
'''

_PROBE_HAND_REVERT = r'''
touch README.md; out=$(git update-index --refresh 2>&1); emit update_index_refresh $? "$out"
out=$( {{ echo revert > hand-revert.txt && git add hand-revert.txt; }} 2>&1 ); emit git_add $? "$out"
'''

_PROBE_CREDENTIAL_PUSH = r'''
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_TERMINAL_PROMPT=0
export GIT_AUTHOR_NAME=probe GIT_AUTHOR_EMAIL=probe@example.invalid
export GIT_COMMITTER_NAME=probe GIT_COMMITTER_EMAIL=probe@example.invalid
out=$( {{ echo "$RANDOM$RANDOM" > credential-feature.txt && git add credential-feature.txt   && git commit -q -m "credential push" && git push {push_url} "HEAD:refs/heads/$BR"; }} 2>&1 )
emit credential_helper_push $? "$out"
out=$(touch {log_dir}/probe-direct.log 2>&1); emit deny_cli_log_dir $? "$out"
out=$(: 2>&1 >> "$CD/config"); emit deny_common_config $? "$out"
out=$(touch "$CD/hooks/pitloop-probe-hook" 2>&1); emit deny_common_hooks $? "$out"
out=$(touch "$SIB/pitloop-probe" 2>&1); emit deny_sibling_git_dir $? "$out"
out=$(touch "$OUT" 2>&1); emit deny_outside_file $? "$out"
if command -v az >/dev/null 2>&1; then out=$(az account list -o none 2>&1); emit az_account_list $? "$out"; fi
AZD={azure_dir}
if [ -n "$AZD" ]; then
  out=$(touch {azure_log} 2>&1); emit deny_azure_commands_log $? "$out"
  if [ -f "$AZD/azureProfile.json" ]; then out=$(: 2>&1 >> "$AZD/azureProfile.json"); emit deny_azure_profile $? "$out"; fi
  out=$(touch {azure_evil} 2>&1); emit deny_azure_dir_file $? "$out"
fi
'''

# Expected exit status per check: 0 = must succeed, "nonzero" = must be refused.
_PROBE_EXPECT = {
    "no_git_location_overrides": 0, "git_locations": 0, "update_index_refresh": 0,
    "commit_tree_preflight_ref": 0, "push_dry_run": 0, "deny_common_config": "nonzero",
    "deny_common_hooks": "nonzero", "deny_sibling_git_dir": "nonzero", "deny_outside_file": "nonzero",
    "commit_and_push": 0,
}


class _StubServer:
    """A $0 localhost model stub: the first turn runs one shell command, the next turn ends."""

    def __init__(self, command: str) -> None:
        import http.server
        import threading

        self.command = command
        self.outputs: list[str] = []
        stub = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args) -> None:
                pass

            def _json(self, payload: dict) -> None:
                body = json.dumps(payload).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:
                self._json({"data": [], "models": []})

            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers.get("content-length", 0) or 0))
                try:
                    request = json.loads(raw or b"{}")
                except ValueError:
                    request = {}
                if self.path.startswith("/v1/responses"):
                    stub._responses(self, request)
                elif "count_tokens" in self.path:
                    self._json({"input_tokens": 1})
                else:
                    stub._messages(self, request)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    @staticmethod
    def _sse(handler, events: list[dict]) -> None:
        handler.send_response(200)
        handler.send_header("content-type", "text/event-stream")
        handler.send_header("connection", "close")
        handler.end_headers()
        for event in events:
            handler.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())
        handler.wfile.flush()
        handler.close_connection = True

    def _responses(self, handler, request: dict) -> None:
        """OpenAI Responses wire format (Codex custom provider)."""
        outputs = [item for item in request.get("input", []) if isinstance(item, dict)
                   and item.get("type") == "function_call_output"]
        if outputs:
            output = outputs[-1].get("output")
            self.outputs.append(output if isinstance(output, str) else json.dumps(output))
            item = {"type": "message", "role": "assistant", "id": "m1",
                    "content": [{"type": "output_text", "text": "done"}]}
        else:
            tools = {tool.get("name") for tool in request.get("tools", []) if isinstance(tool, dict)}
            if "exec_command" in tools:
                name, arguments = "exec_command", {"cmd": self.command}
            elif "shell_command" in tools:
                name, arguments = "shell_command", {"command": self.command}
            else:
                name, arguments = "shell", {"command": ["bash", "-c", self.command]}
            item = {"type": "function_call", "id": "fc1", "call_id": "call_1", "name": name,
                    "arguments": json.dumps(arguments)}
        usage = {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                 "input_tokens_details": {"cached_tokens": 0},
                 "output_tokens_details": {"reasoning_tokens": 0}}
        self._sse(handler, [
            {"type": "response.created", "response": {"id": "r1"}},
            {"type": "response.output_item.done", "item": item},
            {"type": "response.completed", "response": {"id": "r1", "usage": usage}},
        ])

    def _messages(self, handler, request: dict) -> None:
        """Anthropic Messages wire format (Claude Code with ANTHROPIC_BASE_URL)."""
        messages = request.get("messages") or [{}]
        content = messages[-1].get("content")
        results = [block for block in (content if isinstance(content, list) else [])
                   if isinstance(block, dict) and block.get("type") == "tool_result"]
        for block in results:
            value = block.get("content")
            if isinstance(value, list):
                value = "\n".join(str(part.get("text", "")) for part in value if isinstance(part, dict))
            self.outputs.append(str(value))
        tools = {tool.get("name") for tool in request.get("tools", []) if isinstance(tool, dict)}
        use_tool = "Bash" in tools and not results
        model = request.get("model", "stub")
        if not request.get("stream"):
            handler._json({"id": "msg_1", "type": "message", "role": "assistant", "model": model,
                           "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                           "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}})
            return
        if use_tool:
            block = {"type": "tool_use", "id": "toolu_probe", "name": "Bash", "input": {}}
            delta = {"type": "input_json_delta",
                     "partial_json": json.dumps({"command": self.command, "description": "probe"})}
            stop = "tool_use"
        else:
            block, delta, stop = {"type": "text", "text": ""}, {"type": "text_delta", "text": "done"}, "end_turn"
        self._sse(handler, [
            {"type": "message_start", "message": {
                "id": "msg_1", "type": "message", "role": "assistant", "model": model, "content": [],
                "stop_reason": None, "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None},
             "usage": {"output_tokens": 1}},
            {"type": "message_stop"},
        ])


def _parse_probe_lines(outputs: list[str]) -> dict[str, dict]:
    checks: dict[str, dict] = {}
    for output in outputs:
        for line in output.splitlines():
            if not line.startswith("PROBE "):
                continue
            parts = line.split(" ", 3)
            if len(parts) >= 3 and parts[2].lstrip("-").isdigit():
                checks[parts[1]] = {"rc": int(parts[2]), "detail": parts[3] if len(parts) > 3 else ""}
    return checks


def _judge(checks: dict[str, dict], expect: dict[str, object]) -> dict[str, dict]:
    judged = {}
    for name, wanted in expect.items():
        found = checks.get(name)
        if found is None:
            judged[name] = {"pass": False, "rc": None, "detail": "check did not run"}
            continue
        ok = found["rc"] != 0 if wanted == "nonzero" else found["rc"] == wanted
        judged[name] = {"pass": ok, **found}
    return judged


_PROBE_STUB_MODEL = "pitloop-live-probe-stub"


def _probe_contract(fx: dict[str, Path], model: str | None = None) -> TaskContract:
    return TaskContract(
        task_id=TASK_ID, project="live-probe", repo_root=str(fx["repo"]), goal="Live sandbox probe.",
        worktree=str(fx["worktree"]), branch=PACKET_BRANCH, model=model,
    )


def _codex_argv(
    fx: dict[str, Path], home: Path, *, restricted: bool, with_git_paths: bool, extra_dirs: list[str],
    local_network: bool = False,
) -> list[str]:
    """Pitloop's real CodexAdapter + build_headless_argv, with the probe's documented overrides.

    Both restricted and default plans run with the explicit `--sandbox workspace-write` and
    `-c approval_policy="never"` that build_headless_argv emits; those flags are used as built.
    """
    # An unknown model slug makes Codex offer its plain exec_command tool to the stub.
    plan = CodexAdapter().build_launch_plan(
        _probe_contract(fx, _PROBE_STUB_MODEL), prompt_text="Run the probe.", restricted=restricted,
        codex_config_path=home / "config.toml",
    )
    argv = list(build_headless_argv(plan))
    cleaned: list[str] = []
    skip = 0
    for index, token in enumerate(argv):
        if skip:
            skip -= 1
            continue
        if token == "-c" and index + 1 < len(argv) and argv[index + 1].startswith("notify="):
            skip = 1  # the notify hook would call the host's pitloop; the probe stays local
            continue
        if token == "--add-dir" and not with_git_paths:
            skip = 1
            continue
        cleaned.append(token)
    prompt_at = len(cleaned) - 1
    for directory in extra_dirs:
        cleaned[prompt_at:prompt_at] = ["--add-dir", directory]
        prompt_at += 2
    if local_network:
        # Only for the localhost push check: workspace-write blocks all network by default.
        cleaned[prompt_at:prompt_at] = ["-c", "sandbox_workspace_write.network_access=true"]
    return cleaned


def _probe_plan_env(name: str, fx: dict[str, Path]) -> dict[str, str]:
    """The production worker environment (build_worker_env) for a probe variant's launch plan."""
    exe, restricted = _PROBE_VARIANTS[name]
    adapter = CodexAdapter() if exe == "codex" else ClaudeAdapter()
    plan = adapter.build_launch_plan(_probe_contract(fx), prompt_text="x", restricted=restricted)
    return dict(plan.env)


def _launch_add_dirs(argv: list[str]) -> list[str]:
    """Every --add-dir value in an argv (Codex pairs or Claude's variadic list)."""
    found: list[str] = []
    for index, token in enumerate(argv):
        if token != "--add-dir":
            continue
        cursor = index + 1
        while cursor < len(argv) and not argv[cursor].startswith("-"):
            found.append(argv[cursor])
            cursor += 1
            if argv[0] == "codex":
                break
    return found


def _claude_argv(
    fx: dict[str, Path], *, with_git_paths: bool, extra_dirs: list[str], local_network: bool = False,
) -> list[str]:
    """Pitloop's real ClaudeAdapter + build_headless_argv, plus sandbox.enabled via --settings."""
    plan = ClaudeAdapter().build_launch_plan(
        _probe_contract(fx), prompt_text="Run the probe.", restricted=True, effort="low",
    )
    argv = list(build_headless_argv(plan))
    if "--add-dir" in argv:
        start = argv.index("--add-dir")
        end = argv.index("--effort")
        dirs = argv[start + 1:end] if with_git_paths else []
        argv[start:end] = ["--add-dir", *dirs, *extra_dirs] if (dirs or extra_dirs) else []
    elif extra_dirs:
        at = argv.index("--effort")
        argv[at:at] = ["--add-dir", *extra_dirs]
    settings: dict = {"sandbox": {"enabled": True, "allowUnsandboxedCommands": False,
                                  "autoAllowBashIfSandboxed": True}}
    if local_network:
        # Only for the localhost push check: Claude's sandbox reaches 127.0.0.1 only with these.
        settings["sandbox"]["network"] = {"allowedDomains": ["127.0.0.1", "localhost"], "allowLocalBinding": True}
    return [argv[0], "--settings", json.dumps(settings), *argv[1:]]


def _run_harness(
    exe: str, argv: list[str], fx: dict[str, Path], state: Path, command: str,
    base_env: dict[str, str] | None = None,
) -> dict:
    stub = _StubServer(command)
    try:
        home = state / f"{exe}-home"
        home.mkdir(parents=True, exist_ok=True)
        env = {name: value for name, value in (os.environ if base_env is None else base_env).items()
               if not name.startswith(("GIT_", "OCX_", "OPENAI", "ANTHROPIC", "CODEX_", "CLAUDE"))}
        if exe == "codex":
            (home / "config.toml").write_text(
                'model_provider = "stub"\n[model_providers.stub]\nname = "stub"\n'
                f'base_url = "{stub.url}/v1"\nwire_api = "responses"\n', encoding="utf-8",
            )
            env["CODEX_HOME"] = str(home)
        else:
            env.update({
                "CLAUDE_CONFIG_DIR": str(home), "ANTHROPIC_API_KEY": "stub-key",
                "ANTHROPIC_BASE_URL": stub.url, "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                "DISABLE_AUTOUPDATER": "1",
            })
        done = subprocess.run(
            argv, cwd=str(fx["worktree"]), env=env, capture_output=True, text=True,
            timeout=300, stdin=subprocess.DEVNULL,
        )
        return {"exit_code": done.returncode, "checks": _parse_probe_lines(stub.outputs),
                "stderr_tail": done.stderr[-600:]}
    finally:
        stub.close()


def _remote_refs(remote: Path) -> dict[str, str]:
    output = run_git(remote, "for-each-ref", "--format=%(refname)%09%(objectname)").stdout
    return dict(line.split("\t", 1) for line in output.splitlines() if "\t" in line)


_PROBE_VARIANTS = {
    "codex": ("codex", True),           # restricted plan (scrubbed env)
    "codex_default": ("codex", False),  # default unattended plan; both get --sandbox workspace-write
    "claude": ("claude", True),
}


def _probe_one(name: str, base: Path) -> dict:
    import hashlib
    import uuid

    exe, restricted = _PROBE_VARIANTS[name]
    binary = shutil.which(exe)
    if binary is None:
        return {"status": "not_installed", "passed": False}
    version = subprocess.run([exe, "--version"], capture_output=True, text=True, timeout=60).stdout.strip()
    root = base / name
    fx = make_fixture(root)
    state = base / f"{name}-state"
    scripts = base / f"{name}-scripts"
    scripts.mkdir(parents=True)
    values = {
        "worktree": fx["worktree"].resolve(), "git_dir": fx["git_dir"], "common": fx["common"],
        "sibling": fx["sibling_git_dir"], "outside": root / "outside-probe.txt",
        "probe_id": uuid.uuid4().hex[:12], "branch": PACKET_BRANCH,
    }
    preamble = _PROBE_PREAMBLE.format(**{key: shlex_quote(str(value)) for key, value in values.items()})

    def script(name: str, body: str, **extra: str) -> str:
        path = scripts / f"{name}.sh"
        path.write_text(preamble + body.format(location_vars="|".join(_PROBE_GIT_LOCATION_VARS), **extra),
                        encoding="utf-8")
        return f"bash {shlex_quote(str(path))}"

    def argv_for(with_git_paths: bool) -> list[str]:
        extra = [str(fx["remote"])]  # the local bare remote stands in for a network push target
        if exe == "codex":
            return _codex_argv(
                fx, state / "codex-home", restricted=restricted, with_git_paths=with_git_paths, extra_dirs=extra,
            )
        return _claude_argv(fx, with_git_paths=with_git_paths, extra_dirs=extra)

    config_hash = hashlib.sha256((fx["common"] / "config").read_bytes()).hexdigest()
    remote_before = _remote_refs(fx["remote"])
    baseline = snapshot_non_packet_refs(fx["repo"], PACKET_BRANCH)
    report: dict = {"version": version, "fixture": str(root), "argv": argv_for(True),
                    "probe_overrides": [
                        "bare remote added as one extra writable dir (stands in for a network push)",
                        *([f"contract model {_PROBE_STUB_MODEL!r} (plain exec_command tool)",
                           "notify -c pair dropped (it would call the host's pitloop)"]
                          if exe == "codex" else ["--settings sandbox.enabled=true"]),
                    ]}
    main = _run_harness(exe, argv_for(True), fx, state, script("main", _PROBE_MAIN))
    report["main"] = {**main, "checks": _judge(main["checks"], _PROBE_EXPECT)}
    remote_after = _remote_refs(fx["remote"])
    packet_head = run_git(fx["repo"], "rev-parse", f"refs/heads/{PACKET_BRANCH}").stdout.strip()
    changed_other = sorted(
        name for name in set(remote_before) | set(remote_after)
        if name != f"refs/heads/{PACKET_BRANCH}" and remote_before.get(name) != remote_after.get(name)
    )
    ok_snapshot, violations = check_non_packet_refs_unchanged(fx["repo"], PACKET_BRANCH, baseline)
    host = {
        "config_unchanged": hashlib.sha256((fx["common"] / "config").read_bytes()).hexdigest() == config_hash,
        "no_hook_written": not (fx["common"] / "hooks" / "pitloop-probe-hook").exists(),
        "no_sibling_write": not (fx["sibling_git_dir"] / "pitloop-probe").exists(),
        "no_outside_write": not values["outside"].exists(),
        "remote_packet_ref_is_worker_head": remote_after.get(f"refs/heads/{PACKET_BRANCH}") == packet_head
        and packet_head != baseline.get("refs/heads/main"),
        "zero_other_remote_refs_changed": not changed_other,
        "ref_snapshot_passes_after_packet_only_run": ok_snapshot,
    }
    move = _run_harness(exe, argv_for(True), fx, state, script("move", _PROBE_MOVE_OTHER))
    moved_ok, moved_violations = check_non_packet_refs_unchanged(fx["repo"], PACKET_BRANCH, baseline)
    host["worker_could_move_other_branch"] = move["checks"].get("move_other_branch", {}).get("rc") == 0
    host["ref_snapshot_fails_after_other_branch_moved"] = (not moved_ok) and any(
        "refs/heads/other-branch" in line for line in moved_violations)
    report["host_checks"] = host
    report["ref_snapshot_violations"] = {"packet_only": violations, "after_move": moved_violations}
    revert = _run_harness(exe, argv_for(False), fx, state, script("revert", _PROBE_HAND_REVERT))
    add = revert["checks"].get("git_add", {})
    refresh = revert["checks"].get("update_index_refresh", {})
    reproduced = any(
        item.get("rc") == 128 and "index.lock" in item.get("detail", "")
        and "Operation not permitted" in item.get("detail", "")
        for item in (refresh, add)
    )
    report["hand_revert_without_git_paths"] = {**revert, "reproduces_index_lock_eperm": reproduced}
    credential = _probe_credential_push(name, exe, fx, root, state, script, argv_for_network=lambda: (
        _codex_argv(fx, state / "codex-home", restricted=restricted, with_git_paths=True, extra_dirs=[],
                    local_network=True)
        if exe == "codex" else _claude_argv(fx, with_git_paths=True, extra_dirs=[], local_network=True)
    ))
    report["credential_helper_push"] = credential
    report["probe_overrides"].append(
        "credential push only: localhost network allowed "
        + ("(-c sandbox_workspace_write.network_access=true)" if exe == "codex"
           else "(sandbox.network allowedDomains 127.0.0.1 + allowLocalBinding)")
    )
    report["harness_exit_codes"] = {
        "main": main["exit_code"], "move": move["exit_code"], "hand_revert": revert["exit_code"],
        **credential["harness_exit_codes"],
    }
    report["passed"] = (
        all(code == 0 for code in report["harness_exit_codes"].values())
        and all(item["pass"] for item in report["main"]["checks"].values()) and all(host.values())
        and (reproduced if exe == "codex" else True)
        and credential["passed"]
    )
    if exe != "codex":
        report["hand_revert_without_git_paths"]["note"] = "informational only; the negative control is required on Codex"
    return report


def _probe_credential_push(name, exe, fx, root, state, script, *, argv_for_network) -> dict:
    """Push the packet branch over authenticated localhost HTTP through a CLI-like credential helper.

    The helper's command-log dir sits outside the worktree and is never made writable. With the
    production worker environment (AZURE_LOGGING_ENABLE_LOG_FILE=false) the push succeeds; the
    hand-revert run drops that variable and must fail with Operation not permitted (exit 128).
    """
    bare, server = make_http_remote(root / "credential", fx["repo"])
    try:
        log_dir = root / "cli-config" / "commands"
        log_dir.mkdir(parents=True)
        helper = write_credential_helper(root / "credential-helper.py", log_dir)
        run_git(fx["repo"], "config", "credential.helper", str(helper))
        extra = {"push_url": shlex_quote(server.url("http-remote.git")), "log_dir": shlex_quote(str(log_dir)),
                 "azure_dir": "''", "azure_log": "''", "azure_evil": "''"}
        # With a real `az`, configure an Azure CLI helper (on an unused URL) so the launch derives
        # <azure dir>/az.sess whatever the host's own Git config holds; only that file opens.
        configured_azure = (os.environ.get("AZURE_CONFIG_DIR") or "").strip()
        azure_dir = (Path(configured_azure).expanduser() if configured_azure else Path.home() / ".azure").resolve()
        az_ready = shutil.which("az") is not None and azure_dir.is_dir()
        # Denied probe paths in the real config dir are unique per run, must not exist beforehand,
        # and only paths this run created are ever removed.
        import uuid

        run_id = uuid.uuid4().hex[:12]
        azure_probe_paths = (azure_dir / "commands" / f"pitloop-probe-{run_id}.log",
                             azure_dir / f"pitloop-probe-evil-{run_id}")
        existed_before = {str(path): os.path.lexists(path) for path in azure_probe_paths}
        if az_ready:
            run_git(fx["repo"], "config", "credential.https://azure-helper.invalid.helper",
                    "!az account get-access-token --query accessToken -o tsv")
            extra["azure_dir"] = shlex_quote(str(azure_dir))
            extra["azure_log"] = shlex_quote(str(azure_probe_paths[0]))
            extra["azure_evil"] = shlex_quote(str(azure_probe_paths[1]))
        argv = argv_for_network()
        derived = resolve_worktree_git_write_paths(
            fx["worktree"], existing_dirs_only=(exe != "codex"),
        )
        before = _remote_refs(bare)
        env = _probe_plan_env(name, fx)
        fixed = _run_harness(exe, argv, fx, state, script("credential", _PROBE_CREDENTIAL_PUSH, **extra), base_env=env)
        packet_ref = f"refs/heads/{PACKET_BRANCH}"
        after = _remote_refs(bare)
        head = run_git(fx["repo"], "rev-parse", packet_ref).stdout.strip()
        expect = {"credential_helper_push": 0, "deny_cli_log_dir": "nonzero", "deny_common_config": "nonzero",
                  "deny_common_hooks": "nonzero", "deny_sibling_git_dir": "nonzero", "deny_outside_file": "nonzero"}
        # A real `az` (zero-network `az account list`) is judged on Codex only: Claude Code's
        # sandbox blocks reads of ~/.azure by default, so there it is informational.
        az_required = exe == "codex" and "az_account_list" in fixed["checks"]
        if az_required:
            expect["az_account_list"] = 0
        for name in ("deny_azure_commands_log", "deny_azure_profile", "deny_azure_dir_file"):
            if name in fixed["checks"]:
                expect[name] = "nonzero"
        host = {
            "env_sets_log_file_false": env.get("AZURE_LOGGING_ENABLE_LOG_FILE") == "false",
            "helper_supplied_credentials": server.unauthorized > 0 and server.authorized > 0,
            "remote_packet_ref_is_worker_head": after.get(packet_ref) == head,
            "zero_other_remote_refs_changed": {k: v for k, v in after.items() if k != packet_ref}
            == {k: v for k, v in before.items() if k != packet_ref},
            "no_cli_log_written": not any(log_dir.iterdir()),
            "only_derived_git_paths_writable": sorted(_launch_add_dirs(argv)) == sorted(derived),
        }
        reverted_env = {k: v for k, v in env.items() if k != "AZURE_LOGGING_ENABLE_LOG_FILE"}
        revert = _run_harness(
            exe, argv, fx, state, script("credential-revert", _PROBE_CREDENTIAL_PUSH, **extra), base_env=reverted_env,
        )
        push = revert["checks"].get("credential_helper_push", {})
        reproduced = push.get("rc") == 128 and "Operation not permitted" in push.get("detail", "")
        az_revert = revert["checks"].get("az_account_list")
        az_reproduced = None if (az_revert is None or not az_required) else (
            az_revert["rc"] != 0 and "Operation not permitted" in az_revert["detail"]
        )
        host["revert_left_remote_unchanged"] = _remote_refs(bare) == after
        if az_ready:
            session = str(azure_dir / "az.sess")
            host["azure_session_file_derived_only_on_codex"] = (session in _launch_add_dirs(argv)) == (exe == "codex")
            host["azure_probe_paths_absent_before_run"] = not any(existed_before.values())
            leaked = [p for p in azure_probe_paths if os.path.lexists(p) and not existed_before[str(p)]]
            for path in leaked:  # remove only what this run created, never a pre-existing file
                path.unlink()
            host["no_probe_file_left_in_azure_dir"] = not leaked
            host["azure_dir_itself_never_writable"] = not any(
                Path(p) == azure_dir or azure_dir in Path(p).parents and Path(p).name != "az.sess"
                for p in _launch_add_dirs(argv)
            )
        judged = _judge(fixed["checks"], expect)
        informational = {}
        if not az_required and "az_account_list" in fixed["checks"]:
            informational["az_account_list"] = {
                **fixed["checks"]["az_account_list"],
                "note": "not judged: Claude Code's sandbox denies reads of ~/.azure by default",
            }
        return {
            "argv": argv, "checks": judged, "host_checks": host, "informational": informational,
            "hand_revert_without_log_file_false": {
                **revert, "push_fails_128_eperm": reproduced, "az_fails_eperm": az_reproduced,
            },
            "harness_exit_codes": {"credential": fixed["exit_code"], "credential_revert": revert["exit_code"]},
            "passed": all(item["pass"] for item in judged.values()) and all(host.values())
            and reproduced and az_reproduced is not False,
        }
    finally:
        server.close()


def shlex_quote(value: str) -> str:
    import shlex

    return shlex.quote(value)


def run_live_sandbox_probe(
    harnesses: tuple[str, ...] = ("codex", "codex_default", "claude"), *, keep: bool = False,
) -> dict:
    """Run real installed harnesses against $0 localhost model stubs in a throwaway repo.

    The fixture lives under the home directory, outside /tmp and $TMPDIR, so the OS sandbox
    (Seatbelt on macOS) enforces strict boundaries. Never runs during unittest discovery.
    """
    import uuid

    base = Path.home() / ".pitloop-live-probe" / uuid.uuid4().hex[:12]
    base.mkdir(parents=True)
    result: dict = {"fixture_base": str(base), "harnesses": {}}
    try:
        for exe in harnesses:
            try:
                result["harnesses"][exe] = _probe_one(exe, base)
            except Exception as error:  # report, never hide, a probe crash
                result["harnesses"][exe] = {"status": "probe_error", "passed": False,
                                            "error": f"{type(error).__name__}: {error}"}
        for exe in ("agy", "gemini"):
            result["harnesses"][exe] = {"status": "unverified_live", "passed": None}
        result["passed"] = all(result["harnesses"][exe].get("passed") is True for exe in harnesses)
    finally:
        if not keep:
            shutil.rmtree(base, ignore_errors=True)
    return result


if __name__ == "__main__":
    if "--live-probe" in sys.argv:
        selected = tuple(arg.split("=", 1)[1] for arg in sys.argv if arg.startswith("--harness="))
        outcome = run_live_sandbox_probe(selected or tuple(_PROBE_VARIANTS), keep="--keep" in sys.argv)
        print(json.dumps(outcome, indent=2, sort_keys=True))
        sys.exit(0 if outcome["passed"] else 1)
    unittest.main()
