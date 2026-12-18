"""v1.4 CLI wiring: init --from, Codex MCP allowlist on run, load-aware lock/verify, release 1.4.0."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from ocx import cli
from ocx.adapters import ClaudeAdapter, CodexAdapter
from ocx.config import load_config
from ocx.contracts import build_contract
from ocx.critic import run_critic_review
from ocx.state_machine import TaskStateMachine
from ocx.verifier import _load_scaled_command, run_shell_check

ROOT = Path(__file__).resolve().parents[1]

_HERMETIC_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_AUTHOR_NAME": "Test Author",
    "GIT_AUTHOR_EMAIL": "author@example.invalid",
    "GIT_COMMITTER_NAME": "Test Author",
    "GIT_COMMITTER_EMAIL": "author@example.invalid",
}

CODEX_SERVERS = textwrap.dedent("""
    [mcp_servers.context7]
    command = "npx"

    [mcp_servers.pitloop]
    command = "ocx2"

    [mcp_servers.playwright]
    command = "npx"
""")


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-c", "commit.gpgsign=false", *args], cwd=repo, check=True,
                   capture_output=True, text=True)


def _write_profile_repo(repo: Path) -> None:
    repo.mkdir(parents=True)
    (repo / "profile.toml").write_text(
        '[workspace]\nroot = "${HOME}/workspace"\n\n[runtime]\ndefault = "claude"\n\n'
        "[hygiene]\nenabled = true\n\n[adoption]\nmanage_claude_md = true\n"
        "manage_agents_md = false\nmanage_gemini_md = false\n",
        encoding="utf-8",
    )
    (repo / "rules").mkdir()
    (repo / "rules" / "global.md").write_text("Starter rule: keep diffs small.\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial profile")


class CliBase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "home").mkdir()
        self.config_path = self.root / "config.json"
        env = patch.dict(os.environ, {
            **_HERMETIC_GIT_ENV,
            "HOME": str(self.root / "home"),
            "OCX_DB_PATH": str(self.root / "ocx.db"),
            "OCX_STATE_PATH": str(self.root / "state.json"),
            "OCX_LOGS_DIR": str(self.root / "logs"),
            "OCX_CONFIG_PATH": str(self.config_path),
            "OCX_MODELS_PATH": str(self.root / "none.toml"),
            "CODEX_HOME": str(self.root / "codex-home"),
        })
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("PITLOOP_PROFILE", None)

    def run_cli(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli.main(list(argv), prog="pitloop")
        return code, out.getvalue(), err.getvalue()


class InitFromGitCliTests(CliBase):
    def setUp(self) -> None:
        super().setUp()
        self.upstream = self.root / "upstream-profile"
        _write_profile_repo(self.upstream)
        self.dest = self.root / "clones" / "profile-repo"
        self.target_home = self.root / "target-home"
        self.target_home.mkdir()

    def test_dry_run_is_default_and_leaves_dest_untouched(self) -> None:
        code, out, err = self.run_cli(
            "init", "--from", str(self.upstream), "--dest", str(self.dest),
            "--home", str(self.target_home), "--json",
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["dry_run"])
        self.assertFalse(payload["applied"])
        self.assertEqual(payload["action"], "dry_run")
        self.assertEqual(payload["dest_dir"], str(self.dest))
        self.assertFalse(self.dest.exists())
        self.assertEqual(list(self.target_home.iterdir()), [])

    def test_apply_clones_syncs_and_reports(self) -> None:
        code, out, err = self.run_cli(
            "init", "--from", str(self.upstream), "--dest", str(self.dest),
            "--home", str(self.target_home), "--apply", "--json",
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["applied"])
        self.assertEqual(payload["action"], "clone")
        self.assertTrue((self.dest / ".git").exists())
        self.assertTrue((self.dest / "profile.toml").is_file())
        self.assertTrue(payload["sync_report"]["applied_actions"])
        self.assertIsInstance(payload["doctor_report"], dict)

    def test_no_doctor_skips_doctor_report(self) -> None:
        code, out, err = self.run_cli(
            "init", "--from", str(self.upstream), "--dest", str(self.dest),
            "--home", str(self.target_home), "--apply", "--no-doctor", "--json",
        )
        self.assertEqual(code, 0, err)
        self.assertIsNone(json.loads(out)["doctor_report"])

    def test_human_summary_hints_apply_on_dry_run(self) -> None:
        code, out, err = self.run_cli(
            "init", "--from", str(self.upstream), "--dest", str(self.dest), "--home", str(self.target_home),
        )
        self.assertEqual(code, 0, err)
        self.assertIn("mode=dry-run", out)
        self.assertIn(str(self.dest), out)
        self.assertIn("--apply", out)

    def test_bad_url_is_rejected_with_exit_2(self) -> None:
        for bad in ("ext::sh -c id", "--upload-pack=evil", "ftp://example.invalid/repo.git"):
            code, out, err = self.run_cli(
                "init", f"--from={bad}", "--dest", str(self.dest), "--home", str(self.target_home), "--json",
            )
            self.assertEqual(code, 2, (bad, out, err))
            self.assertEqual(out, "")
            self.assertIn("error:", err)
        self.assertFalse(self.dest.exists())

    def test_plain_init_is_unchanged(self) -> None:
        code, out, err = self.run_cli(
            "init", "--dry-run", "--models-path", str(self.root / "m.toml"),
            "--config-path", str(self.root / "c.json"), "--json",
        )
        self.assertEqual(code, 0, err)
        payload = json.loads(out)
        self.assertEqual(payload["models_status"], "would_initialize")
        self.assertNotIn("sync_report", payload)


class LockLoadFlagsCliTests(CliBase):
    def _fake_pytest(self) -> tuple[Path, Path]:
        record = self.root / "argv.json"
        script = self.root / "fake_pytest_runner.py"
        script.write_text(
            "import json, sys\n"
            f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        return script, record

    def test_load_flags_scale_workers_when_load_is_high(self) -> None:
        script, record = self._fake_pytest()
        with patch("ocx.verify_slot.os.getloadavg", return_value=(9.0, 9.0, 9.0)):
            code, _, err = self.run_cli(
                "lock", "--slot", "v14-load", "--load-threshold", "0.01", "--load-workers", "2",
                "--", sys.executable, str(script), "-n", "8", "-q",
            )
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(record.read_text(encoding="utf-8")), ["-n", "2", "-q"])
        self.assertIn("scaling workers 8 -> 2", err)

    def test_without_load_flags_command_is_unchanged(self) -> None:
        script, record = self._fake_pytest()
        with patch("ocx.verify_slot.os.getloadavg", return_value=(9.0, 9.0, 9.0)):
            code, _, err = self.run_cli("lock", "--slot", "v14-load", "--", sys.executable, str(script), "-n", "8")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(record.read_text(encoding="utf-8")), ["-n", "8"])

    def test_invalid_load_flags_are_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            self.run_cli("lock", "--slot", "s", "--load-threshold", "0", "--", "true")
        with self.assertRaises(SystemExit):
            self.run_cli("lock", "--slot", "s", "--load-threshold", "1", "--load-workers", "0", "--", "true")
        code, _, err = self.run_cli("lock", "--slot", "s", "--load-workers", "2", "--", "true")
        self.assertEqual(code, 2)
        self.assertIn("--load-threshold", err)


class VerifyLoadWiringTests(CliBase):
    def test_verify_load_kwargs_are_opt_in(self) -> None:
        self.config_path.write_text(json.dumps({"projects": {
            "heavy": {"verify_load_threshold": 6.5, "verify_load_workers": 3},
        }}), encoding="utf-8")
        cfg = load_config(self.config_path)
        self.assertEqual(cli._verify_load_kwargs(cfg, "heavy"), {"load_threshold": 6.5, "scaled_workers": 3})
        self.assertEqual(cli._verify_load_kwargs(cfg, "light"), {})

    def test_shell_check_scales_pytest_workers_under_load(self) -> None:
        seen: list[list[str]] = []

        def runner(argv, **kwargs):
            seen.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        run_shell_check("acceptance", "python3 -m pytest -n 8 tests", self.root, runner=runner,
                        load_threshold=1.0, scaled_workers=2, loadavg_fn=lambda: (5.0, 5.0, 5.0))
        run_shell_check("acceptance", "python3 -m pytest -n 8 tests", self.root, runner=runner,
                        load_threshold=1.0, scaled_workers=2, loadavg_fn=lambda: (0.5, 0.5, 0.5))
        run_shell_check("acceptance", "python3 -m pytest -n 8 tests", self.root, runner=runner,
                        loadavg_fn=lambda: (50.0, 50.0, 50.0))
        self.assertEqual(seen[0][-1], "python3 -m pytest -n 2 tests")
        self.assertEqual(seen[1][-1], "python3 -m pytest -n 8 tests")
        self.assertEqual(seen[2][-1], "python3 -m pytest -n 8 tests")


class ShellCommandRewriteTests(CliBase):
    HIGH = staticmethod(lambda: (9.0, 9.0, 9.0))

    def scaled(self, command: str, *, load=None) -> str:
        return _load_scaled_command(command, load_threshold=1.0, scaled_workers=2,
                                    loadavg_fn=load or self.HIGH)

    def test_only_worker_digits_change_in_compound_commands(self) -> None:
        cases = {
            'pytest -n 8 tests && echo "$HOME" || true; X=\'a  b\' make': 'pytest -n 2 tests && echo "$HOME" || true; X=\'a  b\' make',
            "cd app && python3 -m pytest -n=8 -q | tee log": "cd app && python3 -m pytest -n=2 -q | tee log",
            "pytest -n8 tests\npytest --numprocesses 6 more": "pytest -n2 tests\npytest --numprocesses 2 more",
            "uv run pytest --numprocesses=12 \"$ARGS\" >out 2>&1": "uv run pytest --numprocesses=2 \"$ARGS\" >out 2>&1",
        }
        for command, expected in cases.items():
            self.assertEqual(self.scaled(command), expected, command)

    def test_quoted_expanded_and_non_pytest_flags_are_untouched(self) -> None:
        for command in (
            "echo -n8 && echo finished",
            "pytest '-n' 8 tests",
            'pytest -n "8" tests',
            "pytest -n $WORKERS tests",
            "pytest -n auto tests",
            "make test -n 8",
            "echo 'pytest -n 8' && true",
            "pytest -n 8 'unterminated",
        ):
            self.assertEqual(self.scaled(command), command, command)

    def test_low_or_unreadable_load_leaves_command_alone(self) -> None:
        command = "pytest -n 8 tests && echo done"
        self.assertEqual(self.scaled(command, load=lambda: (0.5, 0.5, 0.5)), command)

        def broken():
            raise OSError("no load average")

        self.assertEqual(self.scaled(command, load=broken), command)

    def test_real_shell_keeps_operators_and_variable_expansion(self) -> None:
        record = self.root / "argv.json"
        script = self.root / "fake_pytest_runner.py"
        script.write_text(
            "import json, sys\n"
            f"open({str(record)!r}, 'w').write(json.dumps(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        command = (f'MARK="ok value"; {sys.executable} {script} -n 8 "$MARK" '
                   f'&& echo first-finished || echo first-failed; echo "second-$MARK"')
        check = run_shell_check("acceptance", command, self.root, load_threshold=1.0,
                                scaled_workers=2, loadavg_fn=self.HIGH)
        self.assertTrue(check.passed, check.output_excerpt)
        self.assertEqual(json.loads(record.read_text(encoding="utf-8")), ["-n", "2", "ok value"])
        self.assertIn("first-finished", check.output_excerpt)
        self.assertNotIn("first-failed", check.output_excerpt)
        self.assertIn("second-ok value", check.output_excerpt)


class ReviewCriticMcpAllowlistTests(CliBase):
    def setUp(self) -> None:
        super().setUp()
        codex_home = self.root / "codex-home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(CODEX_SERVERS, encoding="utf-8")
        self.repo = self.root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "module.py").write_text("value = 0\n", encoding="utf-8")
        _git(self.repo, "add", "-A")
        _git(self.repo, "commit", "-q", "-m", "base")
        base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, check=True,
                              capture_output=True, text=True).stdout.strip()
        self.db, self.state = self.root / "tasks.db", self.root / "state.json"
        with TaskStateMachine(self.db, self.state) as machine:
            contract = build_contract(
                task_id="candidate", project="sample", repo_root=self.repo, worktree=self.repo,
                goal="Handle input", base_ref="main", base_sha=base, tier=2,
                allowed_paths=("module.py",), acceptance_cmd="true", executor="claude",
            )
            machine.create_task(contract)
            machine.transition_task("sample", "candidate", "running", source="test")
        # The worktree sits on the task's own branch: admission requires branch and HEAD to agree.
        _git(self.repo, "checkout", "-q", "-b", contract.branch)
        (self.repo / "module.py").write_text("value = 1\n", encoding="utf-8")
        _git(self.repo, "commit", "-q", "-am", "change")
        self.commands: list[list[str]] = []
        critic = patch("ocx.cli.run_critic_review", side_effect=self._critic)
        critic.start()
        self.addCleanup(critic.stop)
        mw = patch.dict(os.environ, {"OCX_AUTO_MW": "0", "PITLOOP_AUTO_MW": "0"})
        mw.start()
        self.addCleanup(mw.stop)

    def _critic(self, task, **kwargs):
        def runner(command, **run_kwargs):
            self.commands.append(list(command))
            # CLI review is strict by default: the stub critic reports covering the whole diff.
            payload = {"verdict": "approve", "summary": "Checked", "blockers": [], "notes": [],
                       "reviewed_files": list(kwargs.get("changed_files") or [])}
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        return run_critic_review(task, runner=runner, load_base_rules=False, **kwargs)

    def _review(self) -> list[str]:
        code, _, err = self.run_cli(
            "--db", str(self.db), "--state-out", str(self.state), "verify", "candidate",
            "--config-path", str(self.config_path), "--json",
        )  # Stage 1 must pass on the current HEAD before review
        self.assertEqual(code, 0, err)
        code, _, err = self.run_cli(
            "--db", str(self.db), "--state-out", str(self.state), "review", "candidate",
            "--reviewer", "codex", "--config-path", str(self.config_path), "--json",
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(len(self.commands), 1)
        return self.commands[0]

    def test_review_codex_critic_disables_unlisted_servers(self) -> None:
        self.config_path.write_text(json.dumps({"projects": {"sample": {"executor_mcp_allowlist": ["pitloop"]}}}),
                                    encoding="utf-8")
        command = self._review()
        self.assertEqual(command[:2], ["codex", "exec"])
        self.assertIn("mcp_servers.context7.enabled=false", command)
        self.assertIn("mcp_servers.playwright.enabled=false", command)
        self.assertNotIn("mcp_servers.pitloop.enabled=false", command)

    def test_review_without_allowlist_keeps_critic_command(self) -> None:
        self.config_path.write_text("{}", encoding="utf-8")
        command = self._review()
        self.assertFalse([tok for tok in command if tok.startswith("mcp_servers.")])

    def test_model_fallback_keeps_allowlist(self) -> None:
        with TaskStateMachine(self.db, self.state) as machine:
            task = machine.find_task("candidate", project="sample")
        calls: list[list[str]] = []

        def runner(command, **kwargs):
            calls.append(list(command))
            if len(calls) == 1:
                return subprocess.CompletedProcess(command, 1, "", "model_not_found: unknown model")
            payload = {"verdict": "approve", "summary": "ok", "blockers": [], "notes": []}
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

        run_critic_review(
            task, base_sha=task.base_sha, head_sha="HEAD", diff_text="+value = 1\n", round_num=1,
            reviewer="codex", model="missing-model", runner=runner, load_base_rules=False,
            mcp_allowlist=["pitloop"], codex_config_path=self.root / "codex-home" / "config.toml",
        )
        self.assertEqual(len(calls), 2)
        for command in calls:
            self.assertIn("mcp_servers.context7.enabled=false", command)
            self.assertNotIn("mcp_servers.pitloop.enabled=false", command)


class RunMcpAllowlistTests(CliBase):
    def setUp(self) -> None:
        super().setUp()
        codex_home = self.root / "codex-home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(CODEX_SERVERS, encoding="utf-8")
        self.repo = self.root / "repo-alpha"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("# repo-alpha\n", encoding="utf-8")
        _git(self.repo, "init", "-q", "-b", "main")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "commit", "-q", "-m", "initial")

    def _write_config(self, payload: dict) -> None:
        self.config_path.write_text(json.dumps(payload), encoding="utf-8")

    def _dry_run_argv(self) -> list[str]:
        db, state = str(self.root / "ocx.db"), str(self.root / "state.json")
        code, _, err = self.run_cli(
            "--db", db, "--state-out", state, "cut", "t-mcp", "--repo", str(self.repo),
            "--goal", "demo goal", "--base", "main", "--executor", "codex", "--tier", "2",
            "--acceptance", "true", "--json",
        )
        self.assertEqual(code, 0, err)
        code, out, err = self.run_cli("--db", db, "--state-out", state, "run", "t-mcp", "--dry-run", "--json")
        self.assertEqual(code, 0, err)
        return json.loads(out)["argv"]

    def test_project_allowlist_disables_other_servers_on_codex_run(self) -> None:
        self._write_config({"defaults": {"executor_mcp_allowlist": ["context7"]},
                            "projects": {"repo-alpha": {"executor_mcp_allowlist": ["pitloop"]}}})
        argv = self._dry_run_argv()
        self.assertIn("mcp_servers.context7.enabled=false", argv)
        self.assertIn("mcp_servers.playwright.enabled=false", argv)
        self.assertNotIn("mcp_servers.pitloop.enabled=false", argv)

    def test_default_allowlist_applies_when_project_has_none(self) -> None:
        self._write_config({"defaults": {"executor_mcp_allowlist": ["context7"]}})
        argv = self._dry_run_argv()
        self.assertIn("mcp_servers.pitloop.enabled=false", argv)
        self.assertNotIn("mcp_servers.context7.enabled=false", argv)

    def test_no_allowlist_keeps_codex_argv_unchanged(self) -> None:
        argv = self._dry_run_argv()
        self.assertFalse([tok for tok in argv if tok.startswith("mcp_servers.")])

    def test_non_codex_adapters_get_no_allowlist_kwargs(self) -> None:
        self._write_config({"defaults": {"executor_mcp_allowlist": ["context7"]}})
        cfg = load_config(self.config_path)
        self.assertEqual(cli._codex_mcp_kwargs(ClaudeAdapter(), cfg, "repo-alpha"), {})
        self.assertEqual(cli._codex_mcp_kwargs(CodexAdapter(), cfg, "repo-alpha"), {"mcp_allowlist": ("context7",)})


class VersionTests(unittest.TestCase):
    def test_version_reports_the_module_checkout_from_another_directory(self):
        import ocx

        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        with tempfile.TemporaryDirectory() as tmp:
            for prog in ("pitloop", "ocx"):
                output = subprocess.check_output(
                    [sys.executable, "-B", "-m", prog + ".cli", "--version"],
                    env={**os.environ, "PYTHONPATH": str(ROOT / "src")}, cwd=tmp, text=True,
                )
                self.assertEqual(output.strip(), f"{prog} {ocx.__version__} (development checkout {revision})")

    def test_versions_are_synchronized_and_at_least_1_4_0(self) -> None:
        import ocx
        import pitloop

        match = re.search(r'^version = "([^"]+)"$', (ROOT / "pyproject.toml").read_text(encoding="utf-8"), re.M)
        self.assertIsNotNone(match)
        version = match.group(1)
        self.assertGreaterEqual(tuple(int(p) for p in version.split(".")[:3]), (1, 4, 0))
        self.assertEqual(ocx.__version__, version)
        self.assertEqual(pitloop.__version__, version)
        plan = (ROOT / "PLAN.md").read_text(encoding="utf-8")
        self.assertIn(f"**Current Release:** `v{version}`", plan)
        self.assertIn(f"## Shipped (`v{version}`)", plan)


if __name__ == "__main__":
    unittest.main()
