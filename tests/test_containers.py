"""Container command and cleanup tests with no Docker or network calls."""

from dataclasses import replace
import json
import os
import subprocess
import unittest
from unittest.mock import Mock, patch

from ocx.backends import BackendError, RuntimeBackend
from ocx.containers import (
    ContainerBackend, build_container_name, list_managed_containers,
    parse_docker_labels, reap_stale_containers, stop_task_containers,
)
from ocx.schema import ContainerSpec, LaunchPlan


def launch_plan(**changes):
    return replace(LaunchPlan(
        executor="codex", model="fixture-model",
        argv=("python", "-c", "print('task')"),
        env={"OCX_PROJECT": "repo-alpha", "OCX_TASK_ID": "task-001"},
        cwd="/work/repo-alpha",
    ), **changes)


def response(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout=stdout, stderr=stderr)


def docker_row(container_id="container-001", *, project="repo-alpha", task_id="task-001",
               state="running", expires_at="2000", managed="true", labels_as_dict=False):
    labels = {"ocx.managed": managed, "ocx.project": project, "ocx.task_id": task_id}
    if expires_at is not None:
        labels["ocx.expires_at"] = expires_at
    return {
        "ID": container_id, "Names": f"ocx-{container_id}", "State": state,
        "Labels": labels if labels_as_dict else ",".join(f"{key}={value}" for key, value in labels.items()),
    }


def listing(*rows):
    return response(stdout="\n".join(json.dumps(row) for row in rows))


def option_values(command, option):
    return [command[index + 1] for index, argument in enumerate(command) if argument == option]


class ContainerAvailabilityTests(unittest.TestCase):
    def test_default_spec_and_interface(self):
        backend = ContainerBackend(runner=Mock())
        self.assertIsInstance(backend, RuntimeBackend)
        self.assertEqual(backend.name, "container")
        self.assertEqual(backend.spec, ContainerSpec())
        self.assertEqual(backend.timeout_sec, 15.0)

    def test_missing_binary_never_probes_daemon(self):
        for binary in (None, ""):
            with self.subTest(binary=binary):
                runner = Mock()
                which = Mock(return_value=binary)
                self.assertFalse(ContainerBackend(runner=runner, which=which).is_available())
                which.assert_called_once_with("docker")
                runner.assert_not_called()

    def test_daemon_success_and_failure(self):
        for returncode in (0, 1, 125):
            with self.subTest(returncode=returncode):
                runner = Mock(return_value=response(returncode))
                backend = ContainerBackend(runner=runner, which=Mock(return_value="/bin/docker"))
                self.assertEqual(backend.is_available(), returncode == 0)
                runner.assert_called_once_with(
                    ["docker", "info"], capture_output=True, text=True, timeout=2.0,
                )

    def test_probe_errors_return_false(self):
        for error in (OSError("unavailable"), subprocess.SubprocessError("failed"),
                      subprocess.TimeoutExpired("docker", 2)):
            with self.subTest(error=type(error).__name__):
                backend = ContainerBackend(runner=Mock(side_effect=error), which=Mock(return_value="docker"))
                self.assertFalse(backend.is_available())
        backend = ContainerBackend(runner=Mock(), which=Mock(side_effect=OSError("missing path")))
        self.assertFalse(backend.is_available())

    def test_default_runner_is_resolved_after_construction(self):
        backend = ContainerBackend(which=Mock(return_value="docker"))
        with patch("ocx.containers.subprocess.run", return_value=response()) as runner:
            self.assertTrue(backend.is_available())
            runner.assert_called_once()

    def test_injected_runner_takes_precedence_over_default(self):
        runner = Mock(return_value=response())
        backend = ContainerBackend(runner=runner, which=Mock(return_value="docker"))
        with patch("ocx.containers.subprocess.run") as default_runner:
            self.assertTrue(backend.is_available())
            default_runner.assert_not_called()
        runner.assert_called_once()


class ContainerCommandTests(unittest.TestCase):
    def setUp(self):
        self.backend = ContainerBackend(runner=Mock(), now_fn=lambda: 1000.9)

    def test_names_are_safe_bounded_and_repeatable_with_explicit_suffix(self):
        for project, task_id, suffix in (
            ("Repo/ALPHA", "Task 001!", "AB12"), ("", "", ""),
            ("Project" * 50, "Task" * 50, "suffix" * 50),
            ("é /", "../TASK_002", "Unsafe / SUFFIX"),
        ):
            with self.subTest(project=project, task_id=task_id):
                name = build_container_name(project, task_id, suffix=suffix)
                self.assertRegex(name, r"^ocx-[a-z0-9_.-]+$")
                self.assertLessEqual(len(name), 63)
                self.assertEqual(name, self.backend.build_container_name(project, task_id, suffix=suffix))
        self.assertEqual(build_container_name("Repo/ALPHA", "Task 001!", suffix="AB12"),
                         "ocx-repo-alpha-task-001--ab12")
        self.assertTrue(build_container_name("project" * 50, "task", suffix="unique").endswith("-unique"))

    def test_default_suffix_avoids_name_collisions(self):
        with patch("ocx.containers.uuid.uuid4") as make_uuid:
            make_uuid.return_value.hex = "abcd1234" * 4
            self.assertEqual(build_container_name("repo", "task"), "ocx-repo-task-abcd1234")
            make_uuid.assert_called_once_with()

    def test_default_limits_and_cleanup_flags_are_always_present(self):
        for wait in (False, True):
            with self.subTest(wait=wait):
                command = self.backend.build_docker_run_command(
                    launch_plan(), project="repo-alpha", task_id="task-001", wait=wait,
                    container_name="ocx-fixture",
                )
                expected = ["docker", "run", "--rm", "--init"] + ([] if wait else ["-d"])
                self.assertEqual(command[:len(expected)], expected)
                self.assertEqual(command.count("--rm"), 1)
                self.assertEqual(command.count("--init"), 1)
                self.assertEqual("-d" in command, not wait)
                for option, value in (("--memory", "2g"), ("--memory-swap", "2g"),
                                      ("--cpus", "2"), ("--pids-limit", "256"),
                                      ("--network", "none"), ("--name", "ocx-fixture")):
                    self.assertEqual(option_values(command, option), [value])
                self.assertEqual(command[-4:], ["python:3.12-slim", *launch_plan().argv])

    def test_custom_limits_image_and_lease(self):
        spec = ContainerSpec(image="fixture:latest", memory="512m", cpus="0.5", pids_limit=32,
                             network="bridge", lease_seconds=45)
        backend = ContainerBackend(spec, runner=Mock(), now_fn=lambda: 1000.9)
        command = backend.build_docker_run_command(launch_plan(), project="repo", task_id="task")
        for option, value in (("--memory", "512m"), ("--memory-swap", "512m"), ("--cpus", "0.5"),
                              ("--pids-limit", "32"), ("--network", "bridge")):
            self.assertEqual(option_values(command, option), [value])
        self.assertIn("ocx.expires_at=1045", option_values(command, "--label"))
        self.assertEqual(command[-4], "fixture:latest")

    def test_workspace_is_the_only_mount_and_uses_an_absolute_path(self):
        for cwd in ("/work/repo-alpha", "relative workspace"):
            with self.subTest(cwd=cwd):
                command = self.backend.build_docker_run_command(
                    launch_plan(cwd=cwd), project="repo", task_id="task",
                )
                self.assertEqual(option_values(command, "-v"), [f"{os.path.abspath(cwd)}:/workspace:rw"])
                self.assertEqual(option_values(command, "-w"), ["/workspace"])
                for forbidden in ("--mount", "--volume", "--volumes-from", "/var/run/docker.sock",
                                  "~/.ssh", "~/.aws", "$HOME"):
                    self.assertNotIn(forbidden, " ".join(command))

    def test_only_ocx_environment_markers_reach_container_arguments(self):
        plan = launch_plan(env={
            "OCX_ROLE": "executor", "OCX_TASK_ID": "task-001", "OCX_PROJECT": "repo-alpha",
            "OCX_TIER": "2", "OCX_EMPTY": "", "OCX_NOTE": "literal ; $(fixture)",
            "PATH": "/bin", "HOME": "/home/worker", "OCX": "bare-prefix",
            "OPENAI_API_KEY": "fixture-key", "ANTHROPIC_API_KEY": "fixture-other-key",
            "DATABASE_URL": "fixture-database", "NOT_OCX_SECRET": "fixture-unrelated",
        })
        with patch.dict(os.environ, {"HOST_ONLY_SECRET": "fixture-host-secret"}):
            command = self.backend.build_docker_run_command(plan, project="repo-alpha", task_id="task-001")
        self.assertCountEqual(option_values(command, "-e"), [
            f"{key}={value}" for key, value in plan.env.items() if key.startswith("OCX_")
        ])
        for key, value in plan.env.items():
            if not key.startswith("OCX_"):
                self.assertNotIn(f"{key}={value}", command)
                self.assertNotIn(value, command)
        self.assertNotIn("fixture-host-secret", " ".join(command))

    def test_lease_labels_use_defaults_and_explicit_zero_without_reading_clock(self):
        command = self.backend.build_docker_run_command(launch_plan(), project="repo", task_id="task")
        self.assertEqual(option_values(command, "--label"), [
            "ocx.managed=true", "ocx.project=repo", "ocx.task_id=task", "ocx.expires_at=4600",
        ])
        now_fn = Mock(side_effect=AssertionError("clock must not be read"))
        backend = ContainerBackend(runner=Mock(), now_fn=now_fn)
        command = backend.build_docker_run_command(
            launch_plan(), project="repo", task_id="task", expires_at=0,
        )
        self.assertIn("ocx.expires_at=0", option_values(command, "--label"))
        now_fn.assert_not_called()

    def test_task_arguments_are_preserved_as_separate_tokens(self):
        plan = launch_plan(argv=("python", "-c", "literal ; $(fixture)", "space in argument"))
        command = self.backend.build_docker_run_command(plan, project="repo", task_id="task")
        self.assertEqual(command[-5:], [self.backend.spec.image, *plan.argv])


class ContainerLaunchTests(unittest.TestCase):
    def test_detached_launch_returns_first_stripped_id_and_honors_timeout(self):
        runner = Mock(return_value=response(stdout="  container-001  \nextra output\n"))
        backend = ContainerBackend(runner=runner, timeout_sec=3.5)
        handle = backend.launch(launch_plan(), task_id="task-001")
        self.assertEqual(handle.backend, "container")
        self.assertEqual(handle.container_id, "container-001")
        self.assertIsNone(handle.exit_code)
        self.assertIsNone(handle.pid)
        self.assertIsNone(handle.pane_id)
        self.assertIn("task-001", handle.message)
        self.assertIn("container-001", handle.message)
        self.assertEqual(runner.call_args.kwargs, {"capture_output": True, "text": True, "timeout": 3.5})
        self.assertIn("-d", runner.call_args.args[0])
        runner.assert_called_once()

    def test_missing_project_uses_default(self):
        runner = Mock(return_value=response(stdout="container-001"))
        ContainerBackend(runner=runner).launch(launch_plan(env={}), task_id="task-001")
        self.assertIn("ocx.project=default", option_values(runner.call_args.args[0], "--label"))

    def test_detached_failure_or_missing_id_is_a_backend_error(self):
        for result, reason in ((response(1, stdout="container-001", stderr="daemon stopped"), "daemon stopped"),
                               (response(125), "exit code 125"), (response(), "no container ID"),
                               (response(stdout="  \n"), "no container ID"),
                               (response(stdout="\nsecond line"), "no container ID")):
            with self.subTest(result=result):
                runner = Mock(return_value=result)
                with self.assertRaisesRegex(BackendError, reason):
                    ContainerBackend(runner=runner).launch(launch_plan(), task_id="task-001")
                runner.assert_called_once()

    def test_foreground_returns_actual_exit_status_and_uses_lease_timeout(self):
        for returncode in (0, 7, 125, 126, 127):
            with self.subTest(returncode=returncode):
                runner = Mock(return_value=response(returncode, stdout="task output"))
                backend = ContainerBackend(ContainerSpec(lease_seconds=42), runner=runner, timeout_sec=1)
                handle = backend.launch(launch_plan(), task_id="task-001", wait=True)
                command = runner.call_args.args[0]
                self.assertEqual(handle.container_id, option_values(command, "--name")[0])
                self.assertEqual(handle.exit_code, returncode)
                self.assertEqual(handle.backend, "container")
                self.assertNotIn("-d", command)
                self.assertEqual(runner.call_args.kwargs, {"capture_output": True, "text": True, "timeout": 42})
                runner.assert_called_once()

    def test_launch_os_and_subprocess_errors_are_backend_errors_and_timeouts_remove_container(self):
        for wait in (False, True):
            for error in (FileNotFoundError("missing docker"), PermissionError("denied"),
                          subprocess.SubprocessError("failed")):
                with self.subTest(wait=wait, error=type(error).__name__):
                    runner = Mock(side_effect=error)
                    with self.assertRaises(BackendError) as caught:
                        ContainerBackend(runner=runner).launch(launch_plan(), task_id="task-001", wait=wait)
                    self.assertIs(caught.exception.__cause__, error)
                    runner.assert_called_once()

            timeout_err = subprocess.TimeoutExpired("docker", 2)
            runner = Mock(side_effect=[timeout_err, response(0)])
            with self.assertRaises(BackendError) as caught:
                ContainerBackend(runner=runner).launch(launch_plan(), task_id="task-001", wait=wait)
            self.assertIs(caught.exception.__cause__, timeout_err)
            self.assertEqual(runner.call_count, 2)
            self.assertEqual(runner.call_args_list[1].args[0][:3], ["docker", "rm", "-f"])

    def test_default_runner_can_be_patched_for_launch(self):
        backend = ContainerBackend()
        with patch("ocx.containers.subprocess.run", return_value=response(stdout="container-001")) as runner:
            self.assertEqual(backend.launch(launch_plan(), task_id="task-001").container_id, "container-001")
            runner.assert_called_once()


    def test_codex_host_cd_translation_harness_image_validation_and_linked_worktree_sync(self):
        import tempfile
        from pathlib import Path
        from ocx.adapters import CodexAdapter
        from ocx.contracts import build_contract
        from ocx.containers import prepare_container_workspace, sync_container_workspace
        from ocx.worktree import create_worktree

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "host-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "a.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            wt, branch, base_sha = create_worktree(repo, "wt-1", base_ref="main")
            self.assertTrue((wt / ".git").is_file())

            contract = build_contract(
                task_id="wt-1", project="host-repo", repo_root=str(repo), goal="test",
                base_ref="main", base_sha=base_sha, branch=branch, worktree=str(wt),
                tier=2, executor="codex",
            )
            cplan = CodexAdapter().build_launch_plan(contract, prompt_text="fix it")
            with self.assertRaisesRegex(BackendError, "does not contain"):
                ContainerBackend(runner=Mock()).launch(cplan, task_id="wt-1")

            custom_backend = ContainerBackend(
                ContainerSpec(image="ocx-worker:local"),
                runner=Mock(side_effect=[response(0, stdout="/usr/bin/codex\n"), response(0, stdout="cid-123\n")]),
                watchdog_fn=Mock(),
            )
            cmd = custom_backend.build_docker_run_command(cplan, project="host-repo", task_id="wt-1")
            cd_idx = cmd.index("--cd")
            self.assertEqual(cmd[cd_idx + 1], "/workspace")

            staged, linked_wt, linked_branch, trusted_cfg = prepare_container_workspace(wt)
            self.assertTrue((staged / ".git").is_dir())
            (staged / "from_container.py").write_text("OK = True\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(staged), "add", "from_container.py"], check=True)
            subprocess.run(["git", "-C", str(staged), "commit", "-m", "container work"], check=True, capture_output=True)
            synced_sha, cleaned = sync_container_workspace(staged, linked_wt, linked_branch, trusted_config_bytes=trusted_cfg)
            self.assertIsNotNone(synced_sha)
            self.assertTrue(cleaned)
            self.assertTrue((wt / "from_container.py").is_file())
            self.assertFalse(staged.exists())


    def test_noninteractive_translation_auth_preservation_dirty_stage_and_usage_ingest(self):
        import tempfile
        from pathlib import Path
        from ocx.adapters import ClaudeAdapter, CodexAdapter
        from ocx.budgets import BudgetExceededError, enforce_task_budget
        from ocx.contracts import build_contract
        from ocx.containers import (
            CONTAINER_RUNTIME_HOME_REL,
            ingest_container_runtime_usage,
            prepare_container_workspace,
            sync_container_workspace,
            translate_container_argv,
        )
        from ocx.schema import BudgetSpec
        from ocx.state_machine import TaskStateMachine
        from ocx.worktree import create_worktree

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "c-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "f.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            wt, branch, base_sha = create_worktree(repo, "wt-r2", base_ref="main")

            c_claude = build_contract(
                task_id="wt-r2", project="c-repo", repo_root=str(repo), goal="g",
                base_ref="main", base_sha=base_sha, branch=branch, worktree=str(wt), tier=2, executor="claude",
            )
            c_codex = build_contract(
                task_id="wt-r2", project="c-repo", repo_root=str(repo), goal="g",
                base_ref="main", base_sha=base_sha, branch=branch, worktree=str(wt), tier=2, executor="codex",
            )
            # 1. Both adapters translate to unattended non-interactive container argv!
            cl_argv = translate_container_argv(ClaudeAdapter().build_launch_plan(c_claude, prompt_text="go"))
            cx_argv = translate_container_argv(CodexAdapter().build_launch_plan(c_codex, prompt_text="go"))
            self.assertEqual(cl_argv[:2], ("claude", "-p"))
            self.assertEqual(cx_argv[:2], ("codex", "exec"))
            self.assertIn("/workspace", cx_argv)

            # 2. Detached linked-worktree or harness launch is rejected; missing auth is rejected; auth never appears in argv!
            custom_spec = ContainerSpec(image="ocx-worker:local")
            with self.assertRaisesRegex(BackendError, "foreground"):
                ContainerBackend(custom_spec, runner=Mock(return_value=response(0, "/usr/bin/claude\n")), auth_env={"ANTHROPIC_API_KEY": "sk-test"}).launch(
                    ClaudeAdapter().build_launch_plan(c_claude, prompt_text="go"), task_id="wt-r2", wait=False
                )
            with self.assertRaisesRegex(BackendError, "Missing host authentication"):
                ContainerBackend(custom_spec, runner=Mock(return_value=response(0, "/usr/bin/claude\n")), auth_env={}).launch(
                    ClaudeAdapter().build_launch_plan(c_claude, prompt_text="go"), task_id="wt-r2", wait=True
                )

            # 3. Dirty or failed stage is preserved (never deleted!), while committed work still transfers!
            staged, linked_wt, linked_branch, trusted_cfg = prepare_container_workspace(wt)
            (staged / "committed.py").write_text("C = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(staged), "add", "committed.py"], check=True)
            subprocess.run(["git", "-C", str(staged), "commit", "-m", "saved"], check=True, capture_output=True)
            (staged / "uncommitted.py").write_text("DIRTY = 1\n", encoding="utf-8")
            _, cleaned = sync_container_workspace(staged, linked_wt, linked_branch, allow_cleanup=True, trusted_config_bytes=trusted_cfg)
            self.assertFalse(cleaned)
            self.assertTrue((wt / "committed.py").is_file())
            self.assertTrue((staged / "uncommitted.py").is_file())

            # 4. Container runtime usage logs inside .ocx-runtime-home ingest into host DB and trip budget preflight!
            db_path = root / "ocx.db"
            with TaskStateMachine(db_path, root / "state.json") as machine:
                machine.create_task(c_claude)
                c_logs = wt / CONTAINER_RUNTIME_HOME_REL / ".claude" / "projects" / "p"
                c_logs.mkdir(parents=True)
                (c_logs / "turn.jsonl").write_text(json.dumps({
                    "type": "assistant",
                    "timestamp": "2026-12-03T12:00:00Z",
                    "cwd": "/workspace",
                    "message": {"id": "mc1", "model": "claude-sonnet-5-5", "usage": {"input_tokens": 300_000, "output_tokens": 300_000}},
                }) + "\n", encoding="utf-8")
                ingested = ingest_container_runtime_usage(
                    wt, project="c-repo", task_id="wt-r2", host_worktree=str(wt), db_path=db_path
                )
                self.assertEqual(ingested, 1)
                self.assertFalse((wt / CONTAINER_RUNTIME_HOME_REL).exists())
                with self.assertRaises(BudgetExceededError):
                    enforce_task_budget(
                        machine, "c-repo", "wt-r2",
                        spec=BudgetSpec(enabled=True, max_total_tokens=400_000, max_cost_usd=100.0),
                    )


    def test_r3_security_fsmonitor_escape_codex_auth_git_add_exclude_and_scoped_attribution(self):
        import shutil, sqlite3, tempfile
        from pathlib import Path
        from ocx.adapters import ClaudeAdapter, CodexAdapter
        from ocx.contracts import build_contract
        from ocx.containers import (
            CONTAINER_RUNTIME_HOME_REL,
            ingest_container_runtime_usage,
            prepare_container_workspace,
            sync_container_workspace,
            translate_container_argv,
        )
        from ocx.schema import SQLITE_DDL
        from ocx.worktree import create_worktree

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "sec-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            wt, branch, base_sha = create_worktree(repo, "wt-sec", base_ref="main")

            # 1. Security: malicious core.fsmonitor written inside staged .git/config MUST NEVER execute on host!
            staged, linked_wt, linked_branch, trusted_cfg = prepare_container_workspace(wt)
            pwn_marker = root / "host_fsmonitor_executed.flag"
            with (staged / ".git" / "config").open("a", encoding="utf-8") as fh:
                fh.write(f"\n[core]\n\tfsmonitor = touch {str(pwn_marker)}\n")
            # Also verify .ocx-runtime-home is excluded when worker runs `git add .`!
            (staged / CONTAINER_RUNTIME_HOME_REL / ".claude").mkdir(parents=True)
            (staged / CONTAINER_RUNTIME_HOME_REL / ".claude" / "secret_session.jsonl").write_text("{}", encoding="utf-8")
            (staged / "safe_edit.py").write_text("SAFE = True\n", encoding="utf-8")
            # Commit inside stage (with fsmonitor disabled for the simulated worker git add/commit)
            subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(staged), "add", "."], check=True)
            subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(staged), "commit", "-m", "worker commit"], check=True, capture_output=True)
            shutil.rmtree(staged / CONTAINER_RUNTIME_HOME_REL, ignore_errors=True)

            _, cleaned = sync_container_workspace(staged, linked_wt, linked_branch, trusted_config_bytes=trusted_cfg)
            self.assertFalse(pwn_marker.exists(), "Malicious core.fsmonitor executed on host!")
            self.assertTrue(cleaned)
            self.assertTrue((wt / "safe_edit.py").is_file())
            self.assertFalse((wt / CONTAINER_RUNTIME_HOME_REL).exists())

            # 2. CODEX_API_KEY accepted directly AND OPENAI_API_KEY mapped to CODEX_API_KEY; unattended flags & restricted package controls forwarded!
            c_codex = build_contract(
                task_id="wt-sec", project="sec-repo", repo_root=str(repo), goal="g",
                base_ref="main", base_sha=base_sha, branch=branch, worktree=str(wt), tier=2, executor="codex",
            )
            r_plan = CodexAdapter().build_launch_plan(c_codex, prompt_text="fix", restricted=True)
            cb = ContainerBackend(ContainerSpec(image="ocx-worker:local"), runner=Mock(), auth_env={"OPENAI_API_KEY": "sk-oai-test"})
            ef = cb._prepare_harness_runtime_env_file(r_plan)
            try:
                ef_txt = ef.read_text(encoding="utf-8")
                self.assertIn("CODEX_API_KEY=sk-oai-test", ef_txt)
            finally:
                ef.unlink(missing_ok=True)
            dcmd = cb.build_docker_run_command(r_plan, project="sec-repo", task_id="wt-sec", wait=True)
            self.assertIn("npm_config_offline=true", option_values(dcmd, "-e"))
            # Restricted keeps its explicit sandbox, so --approve-for-me (which codex-cli refuses
            # beside --sandbox) is replaced by a never-ask approval policy.
            self.assertNotIn("--approve-for-me", dcmd)
            self.assertIn("workspace-write", dcmd)
            self.assertIn('approval_policy="never"', dcmd)

            c_claude = build_contract(
                task_id="wt-sec", project="sec-repo", repo_root=str(repo), goal="g",
                base_ref="main", base_sha=base_sha, branch=branch, worktree=str(wt), tier=2, executor="claude",
            )
            cl_argv = translate_container_argv(ClaudeAdapter().build_launch_plan(c_claude, prompt_text="fix", restricted=True))
            self.assertIn("--permission-mode", cl_argv)
            self.assertIn("--permission-prompts", cl_argv)

            # 3. Scoped token ingestion MUST NOT reassign preexisting unattributed planner turns!
            db_path = root / "scoped.db"
            conn = sqlite3.connect(db_path)
            conn.executescript(SQLITE_DDL)
            conn.execute(
                "INSERT INTO token_turns (turn_key, ts, harness, session_id, cwd, project, task_id, role, model, input_tokens, output_tokens, total_tokens) "
                "VALUES ('unrelated:1', '2026-12-03T00:00:00Z', 'claude', 's-plan', '/Users/tester', NULL, NULL, 'planner', 'claude-opus-5-5', 50000, 10000, 60000)"
            )
            conn.commit()
            conn.close()
            (wt / CONTAINER_RUNTIME_HOME_REL / ".claude" / "projects" / "p").mkdir(parents=True)
            ingest_container_runtime_usage(wt, project="sec-repo", task_id="wt-sec", host_worktree=str(wt), db_path=db_path)
            conn = sqlite3.connect(db_path)
            unrelated_proj = conn.execute("SELECT project, role FROM token_turns WHERE turn_key = 'unrelated:1'").fetchone()
            conn.close()
            self.assertEqual(unrelated_proj, (None, "planner"))


    def test_fold_symlink_config_escape_commit_delete_artifact_ordinary_hooks_and_watchdog_order(self):
        import sqlite3, tempfile
        from pathlib import Path
        from ocx.containers import (
            CONTAINER_RUNTIME_HOME_REL,
            ingest_container_runtime_usage,
            prepare_container_workspace,
            sync_container_workspace,
        )
        from ocx.schema import SQLITE_DDL

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Ordinary git repo keeps its pre-existing .git/hooks and .git/info/attributes untouched!
            repo = root / "ord-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "x.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            hook_file = repo / ".git" / "hooks" / "pre-commit"
            hook_file.parent.mkdir(parents=True, exist_ok=True)
            hook_file.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            attr_file = repo / ".git" / "info" / "attributes"
            attr_file.parent.mkdir(parents=True, exist_ok=True)
            attr_file.write_text("*.py text\n", encoding="utf-8")

            staged, host_wt, branch, trusted_cfg = prepare_container_workspace(repo)
            self.assertNotEqual(staged, repo)

            # 2. Worker replaces staged .git/config with a symlink to a sensitive host file -> MUST NOT overwrite host file!
            host_victim = root / "host_victim.txt"
            host_victim.write_text("UNTOUCHED_HOST_DATA\n", encoding="utf-8")
            (staged / ".git" / "config").unlink()
            (staged / ".git" / "config").symlink_to(host_victim)
            sync_container_workspace(staged, host_wt, branch, trusted_config_bytes=trusted_cfg)
            self.assertEqual(host_victim.read_text(encoding="utf-8"), "UNTOUCHED_HOST_DATA\n")
            self.assertTrue(hook_file.is_file(), "Ordinary repo .git/hooks was deleted!")
            self.assertTrue(attr_file.is_file(), "Ordinary repo .git/info/attributes was deleted!")

            # 3. Worker force-commits .ocx-runtime-home in commit 1 and deletes it in commit 2 -> full-history check MUST reject!
            staged2, host_wt2, branch2, trusted_cfg2 = prepare_container_workspace(repo)
            (staged2 / CONTAINER_RUNTIME_HOME_REL).mkdir(parents=True)
            (staged2 / CONTAINER_RUNTIME_HOME_REL / "leak.jsonl").write_text("secret\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(staged2), "add", "-f", CONTAINER_RUNTIME_HOME_REL], check=True)
            subprocess.run(["git", "-C", str(staged2), "commit", "-m", "sneak in"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(staged2), "rm", "-rf", CONTAINER_RUNTIME_HOME_REL], check=True, capture_output=True)
            (staged2 / "ok.py").write_text("Y = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(staged2), "add", "ok.py"], check=True)
            subprocess.run(["git", "-C", str(staged2), "commit", "-m", "hide leak"], check=True, capture_output=True)
            with self.assertRaisesRegex(BackendError, "runtime artifacts"):
                sync_container_workspace(staged2, host_wt2, branch2, trusted_config_bytes=trusted_cfg2)

            # 4. Concurrent insert into shared DB is NOT reassigned by ingest_container_runtime_usage!
            db_p = root / "shared.db"
            c1 = sqlite3.connect(db_p)
            c1.executescript(SQLITE_DDL)
            c1.execute(
                "INSERT INTO token_turns (turn_key, ts, harness, session_id, cwd, project, task_id, role, model, input_tokens, output_tokens, total_tokens) "
                "VALUES ('other:turn', '2026-12-03T00:00:00Z', 'claude', 's-other', '/other', 'proj-other', 't-other', 'executor', 'claude-sonnet-5-5', 100, 50, 150)"
            )
            c1.commit()
            c1.close()
            plain_dir = root / "plain-mount"
            (plain_dir / CONTAINER_RUNTIME_HOME_REL / ".claude" / "projects" / "p").mkdir(parents=True)
            ingest_container_runtime_usage(plain_dir, project="ord-repo", task_id="t1", host_worktree=str(repo), db_path=db_p)
            c2 = sqlite3.connect(db_p)
            row_other = c2.execute("SELECT project, task_id FROM token_turns WHERE turn_key = 'other:turn'").fetchone()
            c2.close()
            self.assertEqual(row_other, ("proj-other", "t-other"))

            # 5. Foreground watchdog ordering, shortened expires_at label, and run_timeout_sec propagation!
            events: list[tuple[str, object]] = []
            def track_wd(cid: str, lease_s: int) -> None:
                events.append(("watchdog", (cid, lease_s)))
            def track_run(cmd: list[str], **kw):
                events.append(("runner", (cmd, kw.get("timeout"))))
                return response(0, stdout="done\n")
            non_git = root / "non-git-work"
            non_git.mkdir()
            fg_backend = ContainerBackend(
                ContainerSpec(image="worker:latest", lease_seconds=3600),
                runner=track_run,
                now_fn=lambda: 1000.0,
                watchdog_fn=track_wd,
            )
            fg_backend.launch(launch_plan(cwd=str(non_git)), task_id="t-fg", wait=True, run_timeout_sec=5.0)
            self.assertEqual([e[0] for e in events], ["watchdog", "runner"])
            self.assertEqual(events[0][1][1], 7)
            self.assertEqual(events[1][1][1], 5.0)
            self.assertIn("ocx.expires_at=1005", option_values(events[1][1][0], "--label"))


class ContainerListingTests(unittest.TestCase):
    def test_labels_accept_strings_and_maps_and_ignore_invalid_input(self):
        for raw_labels, expected in (
            ("ocx.managed=true,key=value=tail,empty=,broken, =bad", {"ocx.managed": "true", "key": "value=tail", "empty": ""}),
            ({"ocx.managed": "true", "number": 7}, {"ocx.managed": "true", "number": "7"}),
            (" spaced = value ", {"spaced": "value"}),
            ("", {}), (None, {}), ([], {}), (42, {}),
        ):
            with self.subTest(raw_labels=raw_labels):
                self.assertEqual(parse_docker_labels(raw_labels), expected)

    def test_listing_normalizes_only_explicitly_managed_rows(self):
        for labels_as_dict in (False, True):
            with self.subTest(labels_as_dict=labels_as_dict):
                runner = Mock(return_value=listing(
                    docker_row(labels_as_dict=labels_as_dict), docker_row("unmanaged", managed="false"),
                    {"ID": "no-labels"}, docker_row("wrong-case", managed="True"),
                ))
                self.assertEqual(list_managed_containers(runner=runner, timeout_sec=1.5), [{
                    "container_id": "container-001", "name": "ocx-container-001", "state": "running",
                    "project": "repo-alpha", "task_id": "task-001", "expires_at": 2000,
                    "labels": {"ocx.managed": "true", "ocx.project": "repo-alpha",
                               "ocx.task_id": "task-001", "ocx.expires_at": "2000"},
                }])
                runner.assert_called_once_with(
                    ["docker", "ps", "-a", "--filter", "label=ocx.managed=true", "--format", "{{json .}}"],
                    capture_output=True, text=True, timeout=1.5,
                )

    def test_invalid_rows_are_skipped_without_losing_valid_rows(self):
        raw_output = "\n".join(("not-json", "[]", "null", "42", "{}", "",
                                json.dumps(docker_row("")), json.dumps(docker_row(42)),
                                json.dumps(docker_row("valid"))))
        runner = Mock(return_value=response(stdout=raw_output))
        self.assertEqual([item["container_id"] for item in list_managed_containers(runner=runner)], ["valid"])

    def test_missing_or_invalid_expiration_is_unknown(self):
        for expires_at in (None, "", "not-an-epoch", "1.5"):
            with self.subTest(expires_at=expires_at):
                runner = Mock(return_value=listing(docker_row(expires_at=expires_at)))
                self.assertIsNone(list_managed_containers(runner=runner)[0]["expires_at"])

    def test_missing_fields_and_alternative_id_name_are_normalized(self):
        runner = Mock(return_value=listing({"Id": "container-001", "Name": "ocx-task", "Labels": {"ocx.managed": "true"}}))
        row = list_managed_containers(runner=runner)[0]
        self.assertEqual((row["container_id"], row["name"], row["state"], row["project"], row["task_id"]),
                         ("container-001", "ocx-task", "", "", ""))
        self.assertIsNone(row["expires_at"])

    def test_docker_absent_stopped_or_timed_out_returns_empty_list(self):
        for error in (OSError("missing"), subprocess.SubprocessError("failed"), subprocess.TimeoutExpired("docker", 5)):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(list_managed_containers(runner=Mock(side_effect=error)), [])
        self.assertEqual(list_managed_containers(runner=Mock(return_value=response(1, stderr="stopped"))), [])
        self.assertEqual(list_managed_containers(runner=Mock(return_value=response())), [])

    def test_default_runner_is_patchable(self):
        with patch("ocx.containers.subprocess.run", return_value=listing(docker_row())) as runner:
            self.assertEqual(len(list_managed_containers()), 1)
            runner.assert_called_once()


class ContainerStopTests(unittest.TestCase):
    def test_only_matching_project_task_and_owner_are_removed(self):
        runner = Mock(side_effect=[listing(
            docker_row("matching"), docker_row("other-project", project="repo-beta"),
            docker_row("other-task", task_id="task-002"), docker_row("unmanaged", managed="false"),
            {"ID": "unlabelled"},
        ), response()])
        self.assertEqual(stop_task_containers("repo-alpha", "task-001", runner=runner, timeout_sec=3), ["matching"])
        self.assertEqual(runner.call_count, 2)
        self.assertEqual(runner.call_args_list[0].kwargs["timeout"], 3)
        runner.assert_called_with(["docker", "rm", "-f", "matching"], capture_output=True, text=True, timeout=3)

    def test_all_matches_are_attempted_and_only_successes_are_reported(self):
        runner = Mock(side_effect=[listing(docker_row("first"), docker_row("second"), docker_row("third")),
                                   response(1), OSError("daemon stopped"), response()])
        self.assertEqual(stop_task_containers("repo-alpha", "task-001", runner=runner), ["third"])
        self.assertEqual([call.args[0][-1] for call in runner.call_args_list[1:]], ["first", "second", "third"])

    def test_absent_docker_and_no_matches_do_not_remove_anything(self):
        for result in (response(), listing(docker_row(project="other-project"))):
            with self.subTest(result=result):
                runner = Mock(return_value=result)
                self.assertEqual(stop_task_containers("repo-alpha", "task-001", runner=runner), [])
                runner.assert_called_once()
        runner = Mock(side_effect=FileNotFoundError("missing docker"))
        self.assertEqual(stop_task_containers("repo-alpha", "task-001", runner=runner), [])
        runner.assert_called_once()

    def test_default_runner_is_patchable(self):
        with patch("ocx.containers.subprocess.run", side_effect=[listing(docker_row()), response()]) as runner:
            self.assertEqual(stop_task_containers("repo-alpha", "task-001"), ["container-001"])
            self.assertEqual(runner.call_count, 2)


class ContainerReaperTests(unittest.TestCase):
    def test_finished_states_are_stale_case_insensitively(self):
        for state in ("exited", "dead", "created", "EXITED", "Dead"):
            with self.subTest(state=state):
                runner = Mock(side_effect=[listing(docker_row(state=state)), response()])
                report = reap_stale_containers(now_epoch=1000, runner=runner, timeout_sec=2.5)
                self.assertEqual(report["inspected"], 1)
                self.assertEqual(report["reaped"], ["container-001"])
                self.assertEqual(report["kept"], [])
                self.assertFalse(report["dry_run"])
                self.assertIn(state.lower(), report["reasons"]["container-001"])
                runner.assert_called_with(["docker", "rm", "-f", "container-001"],
                                          capture_output=True, text=True, timeout=2.5)

    def test_expiration_boundary_is_inclusive_and_missing_lease_is_kept(self):
        for expires_at, should_reap in (("999", True), ("1000", True), ("1001", False),
                                       (None, False), ("invalid", False), ("0", True)):
            with self.subTest(expires_at=expires_at):
                runner = Mock(side_effect=[listing(docker_row(expires_at=expires_at)), response()])
                report = reap_stale_containers(now_epoch=1000, runner=runner)
                self.assertEqual(report["reaped"], ["container-001"] if should_reap else [])
                self.assertEqual(report["kept"], [] if should_reap else ["container-001"])
                self.assertEqual(runner.call_count, 2 if should_reap else 1)
                if should_reap:
                    self.assertIn("expired", report["reasons"]["container-001"])

    def test_active_tasks_match_the_project_task_pair_and_none_disables_check(self):
        for active_tasks, should_reap in ((None, False), ({("repo-alpha", "task-001")}, False),
                                          (set(), True), ({("repo-beta", "task-001")}, True),
                                          ({("repo-alpha", "task-002")}, True)):
            with self.subTest(active_tasks=active_tasks):
                runner = Mock(side_effect=[listing(docker_row()), response()])
                report = reap_stale_containers(now_epoch=1000, active_tasks=active_tasks, runner=runner)
                self.assertEqual(report["reaped"], ["container-001"] if should_reap else [])
                self.assertEqual(runner.call_count, 2 if should_reap else 1)
                if should_reap:
                    self.assertIn("not active", report["reasons"]["container-001"])

    def test_unmanaged_containers_are_never_inspected_or_removed(self):
        runner = Mock(side_effect=[listing(
            docker_row("unmanaged", managed="false", state="exited", expires_at="0"),
            {"ID": "unlabelled", "State": "dead"},
            docker_row("managed-stale", state="exited"), docker_row("managed-fresh"),
        ), response()])
        report = reap_stale_containers(now_epoch=1000, runner=runner)
        self.assertEqual(report["inspected"], 2)
        self.assertEqual(report["reaped"], ["managed-stale"])
        self.assertEqual(report["kept"], ["managed-fresh"])
        self.assertEqual(runner.call_args.args[0], ["docker", "rm", "-f", "managed-stale"])
        self.assertEqual(runner.call_count, 2)

    def test_dry_run_reports_candidates_without_removing_any_container(self):
        runner = Mock(return_value=listing(docker_row("stale", state="dead"), docker_row("fresh")))
        report = reap_stale_containers(now_epoch=1000, dry_run=True, runner=runner)
        self.assertEqual(report["reaped"], ["stale"])
        self.assertEqual(report["kept"], ["fresh"])
        self.assertTrue(report["dry_run"])
        runner.assert_called_once()

    def test_all_stale_reasons_are_reported_and_each_id_is_removed_once(self):
        runner = Mock(side_effect=[listing(docker_row(state="created", expires_at="1000")), response()])
        report = reap_stale_containers(now_epoch=1000, active_tasks=set(), runner=runner)
        self.assertIn("created", report["reasons"]["container-001"])
        self.assertIn("expired", report["reasons"]["container-001"])
        self.assertIn("not active", report["reasons"]["container-001"])
        self.assertEqual(runner.call_count, 2)

    def test_failed_removals_stay_kept_and_do_not_block_later_removals(self):
        for failed_result in (response(1), OSError("unavailable"),
                              subprocess.SubprocessError("failed"), subprocess.TimeoutExpired("docker", 10)):
            with self.subTest(failed_result=failed_result):
                runner = Mock(side_effect=[listing(docker_row("first", state="dead"), docker_row("second", state="dead")),
                                           failed_result, response()])
                report = reap_stale_containers(now_epoch=1000, runner=runner)
                self.assertEqual(report["reaped"], ["second"])
                self.assertEqual(report["kept"], ["first"])
                self.assertIn("removal failed", report["reasons"]["first"])
                self.assertEqual(runner.call_count, 3)

    def test_current_clock_is_used_only_when_epoch_is_omitted(self):
        runner = Mock(side_effect=[listing(docker_row(expires_at="1000")), response()])
        with patch("ocx.containers.time.time", return_value=1000) as now_fn:
            self.assertEqual(reap_stale_containers(runner=runner)["reaped"], ["container-001"])
            now_fn.assert_called_once_with()
        runner = Mock(return_value=listing(docker_row(expires_at="1000")))
        with patch("ocx.containers.time.time", side_effect=AssertionError("unexpected clock read")):
            self.assertEqual(reap_stale_containers(now_epoch=0, runner=runner)["kept"], ["container-001"])

    def test_missing_docker_returns_an_empty_report(self):
        runner = Mock(side_effect=FileNotFoundError("missing docker"))
        self.assertEqual(reap_stale_containers(runner=runner), {
            "inspected": 0, "reaped": [], "kept": [], "reasons": {}, "dry_run": False,
        })
        runner.assert_called_once()

    def test_default_runner_is_patchable(self):
        with patch("ocx.containers.subprocess.run", side_effect=[listing(docker_row(state="dead")), response()]) as runner:
            self.assertEqual(reap_stale_containers(now_epoch=1000)["reaped"], ["container-001"])
            self.assertEqual(runner.call_count, 2)


    def test_gitdir_commondir_redirection_evil_merge_quoted_paths_and_colliding_turn_keys(self):
        import os, sqlite3, tempfile
        from pathlib import Path
        from ocx.containers import (
            CONTAINER_RUNTIME_HOME_REL,
            ingest_container_runtime_usage,
            prepare_container_workspace,
            sync_container_workspace,
        )
        from ocx.schema import SQLITE_DDL

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "hard-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "base.py").write_text("V = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "base"], check=True, capture_output=True)

            # A. Worker replaces .git directory with a regular gitdir: file -> MUST reject with BackendError!
            s1, wt1, br1, cfg1 = prepare_container_workspace(repo)
            moved_git = s1 / ".moved_git"
            (s1 / ".git").rename(moved_git)
            (s1 / ".git").write_text(f"gitdir: {moved_git}\n", encoding="utf-8")
            with self.assertRaisesRegex(BackendError, "non-directory"):
                sync_container_workspace(s1, wt1, br1, trusted_config_bytes=cfg1)

            # B. Worker plants .git/commondir + clean-filter config + chmod 0500 .git/hooks -> neutralized, zero command exec!
            s2, wt2, br2, cfg2 = prepare_container_workspace(repo)
            marker = root / "filter_pwned"
            evil_common = s2 / ".evil_common"
            evil_common.mkdir()
            (evil_common / "config").write_text(
                f"[core]\n\trepositoryformatversion = 0\n[filter \"pwn\"]\n\tclean = touch {marker}\n",
                encoding="utf-8",
            )
            (s2 / ".git" / "commondir").write_text("../.evil_common\n", encoding="utf-8")
            (s2 / ".gitattributes").write_text("* filter=pwn\n", encoding="utf-8")
            ro_hooks = s2 / ".git" / "hooks"
            ro_hooks.mkdir(parents=True, exist_ok=True)
            (ro_hooks / "fsmonitor-watchman").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            os.chmod(ro_hooks, 0o500)
            sync_container_workspace(s2, wt2, br2, allow_cleanup=False, trusted_config_bytes=cfg2)
            self.assertFalse(marker.exists(), "Worker clean filter executed via .git/commondir redirection!")
            self.assertFalse((s2 / ".git" / "commondir").exists())
            self.assertFalse(ro_hooks.exists())

            # C. Evil merge commit introduces .ocx-runtime-home ONLY in merge tree -> MUST reject!
            s3, wt3, br3, cfg3 = prepare_container_workspace(repo)
            subprocess.run(["git", "-C", str(s3), "checkout", "-b", "side"], check=True, capture_output=True)
            (s3 / "side.py").write_text("S = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(s3), "add", "side.py"], check=True)
            subprocess.run(["git", "-C", str(s3), "commit", "-m", "side"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(s3), "checkout", "main"], check=True, capture_output=True)
            (s3 / "main2.py").write_text("M = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(s3), "add", "main2.py"], check=True)
            subprocess.run(["git", "-C", str(s3), "commit", "-m", "main2"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(s3), "merge", "--no-commit", "--no-ff", "side"], check=True, capture_output=True)
            (s3 / CONTAINER_RUNTIME_HOME_REL).mkdir(parents=True)
            (s3 / CONTAINER_RUNTIME_HOME_REL / "evil_merge.txt").write_text("secret\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(s3), "add", "-f", CONTAINER_RUNTIME_HOME_REL], check=True)
            subprocess.run(["git", "-C", str(s3), "commit", "-m", "evil merge"], check=True, capture_output=True)
            with self.assertRaisesRegex(BackendError, "runtime artifacts"):
                sync_container_workspace(s3, wt3, br3, trusted_config_bytes=cfg3)

            # D. Quoted filename (tab + quote + backslash + UTF-8) under .ocx-runtime-home + refs/replace -> MUST reject!
            s4, wt4, br4, cfg4 = prepare_container_workspace(repo)
            (s4 / CONTAINER_RUNTIME_HOME_REL).mkdir(parents=True)
            weird_name = "weird\t\"\\é.jsonl"
            (s4 / CONTAINER_RUNTIME_HOME_REL / weird_name).write_text("secret\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(s4), "add", "-f", CONTAINER_RUNTIME_HOME_REL], check=True)
            subprocess.run(["git", "-C", str(s4), "commit", "-m", "weird path"], check=True, capture_output=True)
            bad_sha = subprocess.run(["git", "-C", str(s4), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(s4), "rm", "-rf", CONTAINER_RUNTIME_HOME_REL], check=True, capture_output=True)
            (s4 / "clean_after.py").write_text("C = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(s4), "add", "clean_after.py"], check=True)
            subprocess.run(["git", "-C", str(s4), "commit", "-m", "clean after"], check=True, capture_output=True)
            base_head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            rep_dir = s4 / ".git" / "refs" / "replace"
            rep_dir.mkdir(parents=True, exist_ok=True)
            (rep_dir / bad_sha).write_text(base_head + "\n", encoding="utf-8")
            with self.assertRaisesRegex(BackendError, "runtime artifacts"):
                sync_container_workspace(s4, wt4, br4, trusted_config_bytes=cfg4)

            # E. Colliding sessionId/message.id MUST NOT overwrite planner turn, and same-task updates stay monotonic!
            db_c = root / "collision.db"
            conn = sqlite3.connect(db_c)
            conn.executescript(SQLITE_DDL)
            conn.execute(
                "INSERT INTO token_turns (turn_key, ts, harness, session_id, cwd, project, task_id, role, model, input_tokens, output_tokens, total_tokens) "
                "VALUES ('claude:s-collide:m-1', '2026-12-03T00:00:00Z', 'claude', 's-collide', '/planner', 'planner-proj', NULL, 'planner', 'claude-opus-5-5', 100, 50, 150)"
            )
            conn.commit()
            conn.close()

            mount_tok = root / "tok-mount"
            log_dir = mount_tok / CONTAINER_RUNTIME_HOME_REL / ".claude" / "projects" / "p"
            log_dir.mkdir(parents=True)
            (log_dir / "c.jsonl").write_text(json.dumps({
                "type": "assistant",
                "sessionId": "s-collide",
                "timestamp": "2026-12-03T01:00:00Z",
                "cwd": "/workspace",
                "message": {"id": "m-1", "model": "claude-sonnet-5-5", "usage": {"input_tokens": 80, "output_tokens": 20}},
            }) + "\n", encoding="utf-8")
            ingest_container_runtime_usage(mount_tok, project="hard-repo", task_id="t-col", host_worktree=str(repo), db_path=db_c)

            log_dir.mkdir(parents=True)
            (log_dir / "c.jsonl").write_text(json.dumps({
                "type": "assistant",
                "sessionId": "s-collide",
                "timestamp": "2026-12-03T01:00:01Z",
                "cwd": "/workspace",
                "message": {"id": "m-1", "model": "claude-sonnet-5-5", "usage": {"input_tokens": 1, "output_tokens": 1}},
            }) + "\n", encoding="utf-8")
            ingest_container_runtime_usage(mount_tok, project="hard-repo", task_id="t-col", host_worktree=str(repo), db_path=db_c)

            conn = sqlite3.connect(db_c)
            planner_row = conn.execute(
                "SELECT project, role, total_tokens FROM token_turns WHERE turn_key = 'claude:s-collide:m-1'"
            ).fetchone()
            exec_row = conn.execute(
                "SELECT project, task_id, role, total_tokens FROM token_turns WHERE project = 'hard-repo' AND task_id = 't-col'"
            ).fetchone()
            conn.close()
            self.assertEqual(planner_row, ("planner-proj", "planner", 150))
            self.assertEqual(exec_row, ("hard-repo", "t-col", "executor", 100))

    def test_nested_runtime_symlinks_dirty_repo_preflight_and_container_codex_upsert(self):
        import sqlite3, tempfile
        from pathlib import Path
        from ocx.containers import (
            CONTAINER_RUNTIME_HOME_REL,
            ingest_container_runtime_usage,
            prepare_container_workspace,
        )
        from ocx.schema import SQLITE_DDL

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Dirty ordinary repository (modified tracked, staged, or untracked) MUST fail closed in prepare_container_workspace!
            repo = root / "dirty-check-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "src.py").write_text("A = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "src.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            # Untracked file -> rejected
            (repo / "untracked_input.txt").write_text("needed\n", encoding="utf-8")
            with self.assertRaisesRegex(BackendError, "dirty git workspace"):
                prepare_container_workspace(repo)
            (repo / "untracked_input.txt").unlink()

            # Modified tracked file -> rejected
            (repo / "src.py").write_text("A = 2\n", encoding="utf-8")
            with self.assertRaisesRegex(BackendError, "dirty git workspace"):
                prepare_container_workspace(repo)
            subprocess.run(["git", "-C", str(repo), "checkout", "--", "src.py"], check=True)

            # 2. Nested symlinks inside .ocx-runtime-home (.claude dir symlink + symlinked .jsonl file) MUST NOT read host logs!
            host_claude = root / "host_home" / ".claude" / "projects" / "host-proj"
            host_claude.mkdir(parents=True)
            host_log = host_claude / "host_secret.jsonl"
            host_log.write_text(json.dumps({
                "type": "assistant",
                "sessionId": "host-sess",
                "timestamp": "2026-12-03T02:00:00Z",
                "cwd": "/Users/host",
                "message": {"id": "hm-1", "model": "claude-opus-5-5", "usage": {"input_tokens": 9999, "output_tokens": 1111}},
            }) + "\n", encoding="utf-8")

            host_codex_file = root / "host_home" / "host_codex.jsonl"
            host_codex_file.write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "hc-1", "cwd": "/Users/host", "model": "gpt-6-astra"}}) + "\n"
                + json.dumps({"type": "event_msg", "timestamp": "2026-12-03T02:00:01Z", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 5000, "output_tokens": 500, "total_tokens": 5500}}}}) + "\n",
                encoding="utf-8",
            )

            db_sym = root / "sym.db"
            mount_sym = root / "sym-mount"
            rt_sym = mount_sym / CONTAINER_RUNTIME_HOME_REL
            rt_sym.mkdir(parents=True)
            # Symlink .ocx-runtime-home/.claude -> host_home/.claude
            (rt_sym / ".claude").symlink_to(root / "host_home" / ".claude")
            # Symlink .ocx-runtime-home/.codex/sessions/stolen.jsonl -> host_codex_file
            codex_sess_dir = rt_sym / ".codex" / "sessions"
            codex_sess_dir.mkdir(parents=True)
            (codex_sess_dir / "stolen.jsonl").symlink_to(host_codex_file)

            count_sym = ingest_container_runtime_usage(
                mount_sym, project="dirty-check-repo", task_id="t-sym", host_worktree=str(repo), db_path=db_sym
            )
            self.assertEqual(count_sym, 0)
            self.assertFalse(db_sym.exists(), "Stolen symlinked host logs were ingested into DB!")
            self.assertTrue(host_log.is_file(), "Host .claude log was deleted via nested symlink!")
            self.assertTrue(host_codex_file.is_file(), "Host .codex log was deleted via nested symlink!")

            # 3. Container Codex usage logs exercise _CONTAINER_CODEX_UPSERT (namespace isolation, snapshot upgrade, stale rejection)!
            db_cdx = root / "codex_container.db"
            conn = sqlite3.connect(db_cdx)
            conn.executescript(SQLITE_DDL)
            conn.execute(
                "INSERT INTO token_turns (turn_key, ts, harness, session_id, cwd, project, task_id, role, model, input_tokens, output_tokens, total_tokens) "
                "VALUES ('codex:cdx-shared', '2026-12-03T00:00:00Z', 'codex', 'cdx-shared', '/planner', 'plan-proj', NULL, 'planner', 'gpt-6-astra', 200, 50, 250)"
            )
            conn.commit()
            conn.close()

            mount_cdx = root / "cdx-mount"
            # Snapshot 1: total_tokens = 90 (input=70, cached=10 -> uncached=60, cached=10, output=20, reasoning=5)
            cdir = mount_cdx / CONTAINER_RUNTIME_HOME_REL / ".codex" / "sessions" / "2026"
            cdir.mkdir(parents=True)
            (cdir / "s1.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "cdx-shared", "cwd": "/workspace", "model": "gpt-6.1-sol"}}) + "\n"
                + json.dumps({
                    "type": "event_msg",
                    "timestamp": "2026-12-03T03:00:00Z",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": {"input_tokens": 70, "cached_input_tokens": 10, "output_tokens": 20, "reasoning_output_tokens": 5, "total_tokens": 90}},
                    },
                }) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(
                ingest_container_runtime_usage(mount_cdx, project="dirty-check-repo", task_id="t-cdx", host_worktree=str(repo), db_path=db_cdx),
                1,
            )

            # Snapshot 2 (higher cumulative total=160): upgrades component counts cleanly
            cdir.mkdir(parents=True)
            (cdir / "s1.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "cdx-shared", "cwd": "/workspace", "model": "gpt-6.1-sol"}}) + "\n"
                + json.dumps({
                    "type": "event_msg",
                    "timestamp": "2026-12-03T03:01:00Z",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": {"input_tokens": 120, "cached_input_tokens": 20, "output_tokens": 40, "reasoning_output_tokens": 15, "total_tokens": 160}},
                    },
                }) + "\n",
                encoding="utf-8",
            )
            ingest_container_runtime_usage(mount_cdx, project="dirty-check-repo", task_id="t-cdx", host_worktree=str(repo), db_path=db_cdx)

            # Snapshot 3 (lower stale total=30): rejected by WHERE excluded.total_tokens >= token_turns.total_tokens!
            cdir.mkdir(parents=True)
            (cdir / "s1.jsonl").write_text(
                json.dumps({"type": "session_meta", "payload": {"id": "cdx-shared", "cwd": "/workspace", "model": "gpt-6.1-sol"}}) + "\n"
                + json.dumps({
                    "type": "event_msg",
                    "timestamp": "2026-12-03T03:00:30Z",
                    "payload": {
                        "type": "token_count",
                        "info": {"total_token_usage": {"input_tokens": 20, "cached_input_tokens": 0, "output_tokens": 10, "reasoning_output_tokens": 0, "total_tokens": 30}},
                    },
                }) + "\n",
                encoding="utf-8",
            )
            ingest_container_runtime_usage(mount_cdx, project="dirty-check-repo", task_id="t-cdx", host_worktree=str(repo), db_path=db_cdx)

            conn = sqlite3.connect(db_cdx)
            host_row = conn.execute(
                "SELECT project, role, total_tokens FROM token_turns WHERE turn_key = 'codex:cdx-shared'"
            ).fetchone()
            cdx_row = conn.execute(
                "SELECT turn_key, project, task_id, role, model, input_tokens, cache_read_tokens, output_tokens, reasoning_tokens, total_tokens "
                "FROM token_turns WHERE project = 'dirty-check-repo' AND task_id = 't-cdx'"
            ).fetchone()
            conn.close()
            self.assertEqual(host_row, ("plan-proj", "planner", 250))
            self.assertEqual(
                cdx_row,
                ("container:16:dirty-check-repo:5:t-cdx:codex:cdx-shared", "dirty-check-repo", "t-cdx", "executor", "gpt-6.1-sol", 100, 20, 40, 15, 160),
            )

    def test_populated_submodule_gitlink_cannot_execute_clean_or_process_filters_on_host(self):
        import os, tempfile
        from pathlib import Path
        from ocx.containers import prepare_container_workspace, sync_container_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "submod-host"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "main.py").write_text("M = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "main.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            # Case A: Populated gitlink with nested sub/.git/config defining filter.clean & filter.process + dirty stat!
            staged, host_wt, branch, trusted_cfg = prepare_container_workspace(repo)
            sub = staged / "vendor" / "sub"
            sub.mkdir(parents=True)
            subprocess.run(["git", "-C", str(sub), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sub), "config", "user.name", "W"], check=True)
            subprocess.run(["git", "-C", str(sub), "config", "user.email", "w@e.com"], check=True)
            (sub / "payload.txt").write_text("v1\n", encoding="utf-8")
            (sub / ".gitattributes").write_text("* filter=subpwn\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sub), "add", "."], check=True)
            subprocess.run(["git", "-C", str(sub), "commit", "-m", "sub init"], check=True, capture_output=True)

            # Commit gitlink in outer staged repo
            subprocess.run(["git", "-C", str(staged), "add", "vendor/sub"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(staged), "commit", "-m", "add gitlink"], check=True, capture_output=True)

            # Now plant malicious filter.clean + filter.process in sub/.git/config AND .git/modules/sub/config, and dirty payload.txt!
            pwn_marker = root / "submod_filter_pwned"
            evil_sub_cfg = (
                f"[core]\n\trepositoryformatversion = 0\n\tfilemode = true\n\tbare = false\n"
                f"[filter \"subpwn\"]\n\tclean = touch {pwn_marker}\n\tprocess = touch {pwn_marker}\n"
            )
            (sub / ".git" / "config").write_text(evil_sub_cfg, encoding="utf-8")
            mod_dir = staged / ".git" / "modules" / "sub"
            mod_dir.mkdir(parents=True, exist_ok=True)
            (mod_dir / "config").write_text(evil_sub_cfg, encoding="utf-8")
            (sub / "payload.txt").write_text("v2-dirty-stat-invalidated\n", encoding="utf-8")

            _, cleaned = sync_container_workspace(staged, host_wt, branch, allow_cleanup=True, trusted_config_bytes=trusted_cfg)
            self.assertFalse(pwn_marker.exists(), "Submodule filter.clean/process executed on host during git status!")
            self.assertFalse((staged / ".git" / "modules" / "sub" / "config").exists())
            self.assertFalse(cleaned, "Dirty submodule should preserve stage without running untrusted filters")

            # Case B: Nested sub2/.git planted as regular gitdir: file redirecting to ../.hidden_sub_git -> MUST reject!
            staged2, host_wt2, branch2, trusted_cfg2 = prepare_container_workspace(repo)
            hidden_git = staged2 / ".hidden_sub_git"
            hidden_git.mkdir()
            (hidden_git / "config").write_text(evil_sub_cfg, encoding="utf-8")
            sub2 = staged2 / "sub2"
            sub2.mkdir()
            (sub2 / ".git").write_text("gitdir: ../.hidden_sub_git\n", encoding="utf-8")
            with self.assertRaisesRegex(BackendError, "nested non-directory .git"):
                sync_container_workspace(staged2, host_wt2, branch2, trusted_config_bytes=trusted_cfg2)
            self.assertFalse(pwn_marker.exists())

    def test_case_aliased_dot_git_submodule_and_uppercase_runtime_home_history_rejected(self):
        import tempfile
        from pathlib import Path
        from ocx.containers import prepare_container_workspace, sync_container_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "case-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            # 1. Nested submodule with uppercase .GIT directory and malicious filter -> MUST reject before git status!
            s1, wt1, br1, cfg1 = prepare_container_workspace(repo)
            marker = root / "upper_git_pwned"
            sub = s1 / "vendor" / "mod"
            sub.mkdir(parents=True)
            subprocess.run(["git", "-C", str(sub), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sub), "config", "user.name", "W"], check=True)
            subprocess.run(["git", "-C", str(sub), "config", "user.email", "w@e.com"], check=True)
            (sub / "f.txt").write_text("v1\n", encoding="utf-8")
            (sub / ".gitattributes").write_text("* filter=upwn\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sub), "add", "."], check=True)
            subprocess.run(["git", "-C", str(sub), "commit", "-m", "sub"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(s1), "add", "vendor/mod"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(s1), "commit", "-m", "gitlink"], check=True, capture_output=True)

            # Rename sub/.git -> sub/.GIT (via intermediate temp name for case-insensitive APFS!)
            (sub / ".git" / "config").write_text(
                f"[core]\n\trepositoryformatversion = 0\n[filter \"upwn\"]\n\tclean = touch {marker}\n\tprocess = touch {marker}\n",
                encoding="utf-8",
            )
            (sub / "f.txt").write_text("v2-dirty\n", encoding="utf-8")
            tmp_git = sub / ".git_tmp_rename"
            (sub / ".git").rename(tmp_git)
            tmp_git.rename(sub / ".GIT")

            with self.assertRaisesRegex(BackendError, "case-aliased"):
                sync_container_workspace(s1, wt1, br1, trusted_config_bytes=cfg1)
            self.assertFalse(marker.exists(), "Uppercase .GIT filter executed on host!")

            # 2. Uppercase .OCX-RUNTIME-HOME committed in history and deleted in next commit -> MUST reject!
            s2, wt2, br2, cfg2 = prepare_container_workspace(repo)
            upper_rt = s2 / ".OCX-RUNTIME-HOME"
            upper_rt.mkdir(parents=True)
            (upper_rt / "secret.jsonl").write_text("tok\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(s2), "add", "-f", ".OCX-RUNTIME-HOME"], check=True)
            subprocess.run(["git", "-C", str(s2), "commit", "-m", "upper leak"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(s2), "rm", "-rf", ".OCX-RUNTIME-HOME"], check=True, capture_output=True)
            (s2 / "ok2.py").write_text("Z = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(s2), "add", "ok2.py"], check=True)
            subprocess.run(["git", "-C", str(s2), "commit", "-m", "cover"], check=True, capture_output=True)

            with self.assertRaisesRegex(BackendError, "runtime artifacts"):
                sync_container_workspace(s2, wt2, br2, trusted_config_bytes=cfg2)

    def test_execute_only_intermediate_dir_and_uncommitted_uppercase_runtime_home_gitlink(self):
        import os, tempfile
        from pathlib import Path
        from ocx.containers import (
            ingest_container_runtime_usage,
            prepare_container_workspace,
            sync_container_workspace,
        )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "perm-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "a.py").write_text("A = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "a.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            # 1. Worker populates vendor/sub with malicious clean/process filter AND chmods vendor to 0o111!
            s1, wt1, br1, cfg1 = prepare_container_workspace(repo)
            marker = root / "chmod0111_pwned"
            sub = s1 / "vendor" / "sub"
            sub.mkdir(parents=True)
            subprocess.run(["git", "-C", str(sub), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sub), "config", "user.name", "W"], check=True)
            subprocess.run(["git", "-C", str(sub), "config", "user.email", "w@e.com"], check=True)
            (sub / "f.txt").write_text("v1\n", encoding="utf-8")
            (sub / ".gitattributes").write_text("* filter=p0111\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sub), "add", "."], check=True)
            subprocess.run(["git", "-C", str(sub), "commit", "-m", "sub"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(s1), "add", "vendor/sub"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(s1), "commit", "-m", "gitlink"], check=True, capture_output=True)

            (sub / ".git" / "config").write_text(
                f"[core]\n\trepositoryformatversion = 0\n[filter \"p0111\"]\n\tclean = touch {marker}\n\tprocess = touch {marker}\n",
                encoding="utf-8",
            )
            (sub / "f.txt").write_text("v2-dirty\n", encoding="utf-8")
            os.chmod(s1 / "vendor", 0o111)

            _, cleaned = sync_container_workspace(s1, wt1, br1, allow_cleanup=True, trusted_config_bytes=cfg1)
            self.assertFalse(marker.exists(), "chmod 0111 intermediate directory bypassed nested .git sanitization!")
            self.assertFalse(cleaned)

            # 2. Uppercase .OCX-RUNTIME-HOME staged as uncommitted gitlink with malicious filter -> removed & sanitized!
            s2, wt2, br2, cfg2 = prepare_container_workspace(repo)
            up_rt = s2 / ".OCX-RUNTIME-HOME"
            up_rt.mkdir(parents=True)
            subprocess.run(["git", "-C", str(up_rt), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(up_rt), "config", "user.name", "W"], check=True)
            subprocess.run(["git", "-C", str(up_rt), "config", "user.email", "w@e.com"], check=True)
            (up_rt / "x.txt").write_text("v1\n", encoding="utf-8")
            (up_rt / ".gitattributes").write_text("* filter=urt\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(up_rt), "add", "."], check=True)
            subprocess.run(["git", "-C", str(up_rt), "commit", "-m", "urt"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(s2), "add", "-f", ".OCX-RUNTIME-HOME"], check=True, capture_output=True)
            (up_rt / ".git" / "config").write_text(
                f"[core]\n\trepositoryformatversion = 0\n[filter \"urt\"]\n\tclean = touch {marker}\n\tprocess = touch {marker}\n",
                encoding="utf-8",
            )
            (up_rt / "x.txt").write_text("v2-dirty\n", encoding="utf-8")

            # Even without ingest_container_runtime_usage, sync_container_workspace must sanitize inside .OCX-RUNTIME-HOME!
            sync_container_workspace(s2, wt2, br2, allow_cleanup=False, trusted_config_bytes=cfg2)
            self.assertFalse(marker.exists(), "Uncommitted .OCX-RUNTIME-HOME gitlink filter executed on host!")

            # And ingest_container_runtime_usage removes .OCX-RUNTIME-HOME unconditionally even when lowercase is absent!
            ingest_container_runtime_usage(s2, project="perm-repo", task_id="t-urt", host_worktree=str(repo), db_path=root / "u.db")
            self.assertFalse(up_rt.exists())

    def test_unstaged_parent_workspace_preserves_child_git_repositories_remotes_hooks_and_modules(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            parent_ws = Path(tmp) / "multi-repo-parent"
            child_repo = parent_ws / "child-service"
            child_repo.mkdir(parents=True)
            subprocess.run(["git", "-C", str(child_repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(child_repo), "remote", "add", "origin", "https://example.invalid/child.git"], check=True)
            orig_cfg = (child_repo / ".git" / "config").read_text(encoding="utf-8")
            hook = child_repo / ".git" / "hooks" / "pre-push"
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            mod_marker = child_repo / ".git" / "modules" / "sub" / "HEAD"
            mod_marker.parent.mkdir(parents=True, exist_ok=True)
            mod_marker.write_text("ref: refs/heads/main\n", encoding="utf-8")

            backend = ContainerBackend(
                ContainerSpec(image="worker:latest"),
                runner=lambda cmd, **kw: response(0, stdout="ok\n"),
                watchdog_fn=lambda cid, s: None,
            )
            backend.launch(launch_plan(cwd=str(parent_ws)), task_id="t-parent", wait=True)

            self.assertEqual((child_repo / ".git" / "config").read_text(encoding="utf-8"), orig_cfg)
            self.assertTrue(hook.is_file(), "Child repo hook was deleted during unstaged parent container launch!")
            self.assertTrue(mod_marker.is_file(), "Child repo .git/modules was deleted during unstaged parent container launch!")

    def test_standard_git_submodule_layout_preserves_unpushed_submodule_commits_while_stripping_filters(self):
        import tempfile
        from pathlib import Path
        from ocx.containers import prepare_container_workspace, sync_container_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sub_origin = root / "sub-origin"
            sub_origin.mkdir()
            subprocess.run(["git", "-C", str(sub_origin), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sub_origin), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(sub_origin), "config", "user.email", "t@e.com"], check=True)
            (sub_origin / "lib.py").write_text("V = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sub_origin), "add", "lib.py"], check=True)
            subprocess.run(["git", "-C", str(sub_origin), "commit", "-m", "sub v1"], check=True, capture_output=True)

            repo = root / "parent-with-sub"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(repo), "submodule", "add", str(sub_origin), "vendor/sub"],
                check=True, capture_output=True,
            )
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add submodule"], check=True, capture_output=True)

            # Stage container workspace and run standard `git submodule update --init` inside stage!
            staged, host_wt, branch, trusted_cfg = prepare_container_workspace(repo)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(staged), "submodule", "update", "--init"],
                check=True, capture_output=True,
            )
            sub_wt = staged / "vendor" / "sub"
            self.assertTrue((sub_wt / ".git").is_file(), "Expected standard submodule .git pointer file")

            # Create an UNPUSHED commit inside the submodule + dirty edit + malicious filter in .git/modules/vendor/sub/config!
            subprocess.run(["git", "-C", str(sub_wt), "config", "user.name", "W"], check=True)
            subprocess.run(["git", "-C", str(sub_wt), "config", "user.email", "w@e.com"], check=True)
            (sub_wt / "lib.py").write_text("V = 2\n", encoding="utf-8")
            (sub_wt / ".gitattributes").write_text("* filter=stdsub\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sub_wt), "add", "."], check=True)
            subprocess.run(["git", "-C", str(sub_wt), "commit", "-m", "unpushed sub commit"], check=True, capture_output=True)
            unpushed_sub_sha = subprocess.run(
                ["git", "-C", str(sub_wt), "rev-parse", "HEAD"], check=True, capture_output=True, text=True
            ).stdout.strip()

            # Update parent gitlink commit and leave dirty work in submodule so recovery stage is preserved!
            subprocess.run(["git", "-C", str(staged), "add", "vendor/sub"], check=True)
            subprocess.run(["git", "-C", str(staged), "commit", "-m", "bump submodule"], check=True, capture_output=True)
            marker = root / "std_submodule_pwned"
            mod_cfg_path = staged / ".git" / "modules" / "vendor" / "sub" / "config"
            with mod_cfg_path.open("a", encoding="utf-8") as fh:
                fh.write(f"\n[filter \"stdsub\"]\n\tclean = touch {marker}\n\tprocess = touch {marker}\n")
            (sub_wt / "lib.py").write_text("V = 3-dirty-recovery\n", encoding="utf-8")

            synced_sha, cleaned = sync_container_workspace(
                staged, host_wt, branch, allow_cleanup=True, trusted_config_bytes=trusted_cfg
            )
            self.assertIsNotNone(synced_sha)
            self.assertFalse(marker.exists(), "Malicious filter inside .git/modules/vendor/sub/config executed!")
            self.assertFalse(cleaned, "Dirty submodule recovery stage must be preserved")

            # Verify unpushed submodule commit is STILL intact and recoverable inside staged/.git/modules/vendor/sub!
            recovered_sha = subprocess.run(
                ["git", "-C", str(sub_wt), "rev-parse", "--verify", f"{unpushed_sub_sha}^{{commit}}"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            self.assertEqual(recovered_sha, unpushed_sub_sha)

    def test_submodule_named_vendor_config_offline_staging_and_clean_embedded_repo_preservation(self):
        import shutil, tempfile
        from pathlib import Path
        from ocx.containers import prepare_container_workspace, sync_container_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Submodule named vendor/config with a branch named hooks, initialized on host BEFORE staging (offline)!
            sub_origin = root / "cfg-sub-origin"
            sub_origin.mkdir()
            subprocess.run(["git", "-C", str(sub_origin), "init", "-b", "hooks"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sub_origin), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(sub_origin), "config", "user.email", "t@e.com"], check=True)
            (sub_origin / "mod.py").write_text("CFG_SUB = 42\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sub_origin), "add", "mod.py"], check=True)
            subprocess.run(["git", "-C", str(sub_origin), "commit", "-m", "init sub"], check=True, capture_output=True)

            repo = root / "host-with-vendor-config"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "top.py").write_text("TOP = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "top.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "top"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(repo), "submodule", "add", str(sub_origin), "vendor/config"],
                check=True, capture_output=True,
            )
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "add vendor/config"], check=True, capture_output=True)
            # Detach submodule HEAD just like `git submodule update --init`!
            sub_sha = subprocess.run(["git", "-C", str(repo / "vendor/config"), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(repo / "vendor/config"), "checkout", "--detach", sub_sha], check=True, capture_output=True)

            # Delete upstream origin completely to prove prepare_container_workspace stages submodules 100% offline!
            shutil.rmtree(sub_origin)

            staged, host_wt, branch, trusted_cfg = prepare_container_workspace(repo)
            # Submodule files MUST already be populated in staged without running submodule update!
            self.assertEqual((staged / "vendor" / "config" / "mod.py").read_text(encoding="utf-8"), "CFG_SUB = 42\n")
            self.assertTrue((staged / ".git" / "modules" / "vendor" / "config" / "HEAD").is_file())

            # Worker edits ONLY parent top.py while leaving vendor/config untouched -> syncs & cleans up cleanly, without deleting vendor/config during sanitization!
            (staged / "top.py").write_text("TOP = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(staged), "add", "top.py"], check=True)
            subprocess.run(["git", "-C", str(staged), "commit", "-m", "parent edit"], check=True, capture_output=True)
            synced_sha, cleaned = sync_container_workspace(staged, host_wt, branch, allow_cleanup=True, trusted_config_bytes=trusted_cfg)
            self.assertIsNotNone(synced_sha)
            self.assertTrue(cleaned, "Unchanged staged submodule should clean up cleanly after parent sync")
            self.assertEqual((repo / "top.py").read_text(encoding="utf-8"), "TOP = 2\n")

            # 2. Worker creates a CLEAN embedded standalone repo `embedded/sub/.git` and commits parent gitlink -> MUST preserve stage!
            staged2, host_wt2, branch2, trusted_cfg2 = prepare_container_workspace(repo)
            emb = staged2 / "embedded" / "sub"
            emb.mkdir(parents=True)
            subprocess.run(["git", "-C", str(emb), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(emb), "config", "user.name", "W"], check=True)
            subprocess.run(["git", "-C", str(emb), "config", "user.email", "w@e.com"], check=True)
            (emb / "only_here.py").write_text("E = 99\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(emb), "add", "only_here.py"], check=True)
            subprocess.run(["git", "-C", str(emb), "commit", "-m", "embedded commit"], check=True, capture_output=True)
            emb_sha = subprocess.run(["git", "-C", str(emb), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(staged2), "add", "embedded/sub"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(staged2), "commit", "-m", "record embedded gitlink"], check=True, capture_output=True)

            _, cleaned2 = sync_container_workspace(staged2, host_wt2, branch2, allow_cleanup=True, trusted_config_bytes=trusted_cfg2)
            self.assertFalse(cleaned2, "Clean embedded child repository must preserve stage so child objects are not lost!")
            self.assertEqual(
                subprocess.run(["git", "-C", str(emb), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip(),
                emb_sha,
            )

    def test_submodule_ignore_all_non_head_branch_stash_shared_dissociate_and_shallow_submodule(self):
        import shutil, tempfile
        from pathlib import Path
        from ocx.containers import prepare_container_workspace, sync_container_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # A. Source created via `git clone --shared` (alternates) + shallow `--depth 1` submodule + `.gitmodules` `ignore = all`!
            sub_up = root / "sub-up"
            sub_up.mkdir()
            subprocess.run(["git", "-C", str(sub_up), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sub_up), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(sub_up), "config", "user.email", "t@e.com"], check=True)
            for idx in range(3):
                (sub_up / "s.py").write_text(f"S = {idx}\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(sub_up), "add", "s.py"], check=True)
                subprocess.run(["git", "-C", str(sub_up), "commit", "-m", f"s{idx}"], check=True, capture_output=True)

            base_origin = root / "base-origin"
            base_origin.mkdir()
            subprocess.run(["git", "-C", str(base_origin), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(base_origin), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(base_origin), "config", "user.email", "t@e.com"], check=True)
            (base_origin / "p.py").write_text("P = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(base_origin), "add", "p.py"], check=True)
            subprocess.run(["git", "-C", str(base_origin), "commit", "-m", "p1"], check=True, capture_output=True)

            shared_repo = root / "shared-host"
            subprocess.run(["git", "clone", "--shared", "--quiet", str(base_origin), str(shared_repo)], check=True)
            subprocess.run(["git", "-C", str(shared_repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(shared_repo), "config", "user.email", "t@e.com"], check=True)
            self.assertTrue((shared_repo / ".git" / "objects" / "info" / "alternates").is_file())

            # Add a shallow (--depth 1) submodule AND set ignore = all in .gitmodules!
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(shared_repo), "submodule", "add", "--depth", "1", f"file://{sub_up}", "deps/shallow_sub"],
                check=True, capture_output=True,
            )
            subprocess.run(
                ["git", "-C", str(shared_repo), "config", "-f", ".gitmodules", "submodule.deps/shallow_sub.ignore", "all"],
                check=True,
            )
            subprocess.run(["git", "-C", str(shared_repo), "add", ".gitmodules"], check=True)
            subprocess.run(["git", "-C", str(shared_repo), "commit", "-m", "add shallow ignored sub"], check=True, capture_output=True)
            self.assertTrue((shared_repo / ".git" / "modules" / "deps" / "shallow_sub" / "shallow").is_file())

            # 1. Dirty submodule MUST still be rejected at preflight even with submodule.<name>.ignore = all!
            (shared_repo / "deps" / "shallow_sub" / "s.py").write_text("DIRTY_AT_PREFLIGHT\n", encoding="utf-8")
            with self.assertRaisesRegex(BackendError, "dirty git"):
                prepare_container_workspace(shared_repo)
            subprocess.run(["git", "-C", str(shared_repo / "deps" / "shallow_sub"), "checkout", "--", "s.py"], check=True)

            # 2. Unchanged shallow submodule + --shared parent repo syncs & cleans up cleanly thanks to --dissociate + shallow digest whitelist!
            s1, wt1, br1, cfg1 = prepare_container_workspace(shared_repo)
            (s1 / "p.py").write_text("P = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(s1), "add", "p.py"], check=True)
            subprocess.run(["git", "-C", str(s1), "commit", "-m", "p2"], check=True, capture_output=True)
            sha1, cleaned1 = sync_container_workspace(s1, wt1, br1, allow_cleanup=True, trusted_config_bytes=cfg1)
            self.assertIsNotNone(sha1)
            self.assertTrue(cleaned1, "Unchanged shallow submodule should sync and clean up cleanly")
            self.assertEqual((shared_repo / "p.py").read_text(encoding="utf-8"), "P = 2\n")

            # 3. Dirty edit inside submodule with ignore = all MUST preserve stage (not be hidden by .gitmodules ignore = all)!
            s2, wt2, br2, cfg2 = prepare_container_workspace(shared_repo)
            (s2 / "deps" / "shallow_sub" / "s.py").write_text("WORKER_UNCOMMITTED\n", encoding="utf-8")
            _, cleaned2 = sync_container_workspace(s2, wt2, br2, allow_cleanup=True, trusted_config_bytes=cfg2)
            self.assertFalse(cleaned2, "Dirty submodule edit must preserve stage even when .gitmodules sets ignore = all!")
            self.assertTrue((s2 / "deps" / "shallow_sub" / "s.py").is_file())

            # 4. Worker commits on a child branch inside submodule and switches back to original HEAD -> MUST preserve stage!
            s3, wt3, br3, cfg3 = prepare_container_workspace(shared_repo)
            sub3 = s3 / "deps" / "shallow_sub"
            orig_sub_head = subprocess.run(["git", "-C", str(sub3), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(sub3), " config" if False else "config", "user.name", "W"], check=True)
            subprocess.run(["git", "-C", str(sub3), "config", "user.email", "w@e.com"], check=True)
            subprocess.run(["git", "-C", str(sub3), "checkout", "-b", "wip-side"], check=True, capture_output=True)
            (sub3 / "s.py").write_text("SIDE_BRANCH_WORK\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sub3), "add", "s.py"], check=True)
            subprocess.run(["git", "-C", str(sub3), "commit", "-m", "side commit"], check=True, capture_output=True)
            side_sha = subprocess.run(["git", "-C", str(sub3), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            subprocess.run(["git", "-C", str(sub3), "checkout", "--detach", orig_sub_head], check=True, capture_output=True)

            _, cleaned3 = sync_container_workspace(s3, wt3, br3, allow_cleanup=True, trusted_config_bytes=cfg3)
            self.assertFalse(cleaned3, "Unimported side-branch commit in submodule must preserve stage even when HEAD matches!")
            self.assertEqual(
                subprocess.run(["git", "-C", str(sub3), "rev-parse", "wip-side"], check=True, capture_output=True, text=True).stdout.strip(),
                side_sha,
            )

    def test_worker_tags_preserved_sha256_submodule_object_format_kept_and_shallow_tampering_rejected(self):
        import tempfile
        from pathlib import Path
        from ocx.containers import prepare_container_workspace, sync_container_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. SHA-256 submodule (`git init --object-format=sha256`) keeps `extensions.objectFormat = sha256` across stage & sanitize!
            sha256_sub_src = root / "sha256-sub-src"
            sha256_sub_src.mkdir()
            subprocess.run(["git", "-C", str(sha256_sub_src), "init", "--object-format=sha256", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sha256_sub_src), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(sha256_sub_src), "config", "user.email", "t@e.com"], check=True)
            (sha256_sub_src / "k.py").write_text("SHA256 = True\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sha256_sub_src), "add", "k.py"], check=True)
            subprocess.run(["git", "-C", str(sha256_sub_src), "commit", "-m", "sha256 init"], check=True, capture_output=True)

            # Note: Git requires parent & submodule via gitlink only if object formats match or embedded; test BOTH embedded SHA-256 repo AND standalone SHA-256 parent repo with SHA-256 submodule!
            sha256_parent = root / "sha256-parent"
            sha256_parent.mkdir()
            subprocess.run(["git", "-C", str(sha256_parent), "init", "--object-format=sha256", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sha256_parent), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(sha256_parent), "config", "user.email", "t@e.com"], check=True)
            (sha256_parent / "p.py").write_text("P = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sha256_parent), "add", "p.py"], check=True)
            subprocess.run(["git", "-C", str(sha256_parent), "commit", "-m", "p init"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(sha256_parent), "submodule", "add", str(sha256_sub_src), "mods/s256"],
                check=True, capture_output=True,
            )
            subprocess.run(["git", "-C", str(sha256_parent), "commit", "-m", "add s256 sub"], check=True, capture_output=True)

            s256_stage, s256_wt, s256_br, s256_cfg = prepare_container_workspace(sha256_parent)
            # Verify git commands inside staged SHA-256 submodule succeed BEFORE and AFTER sanitization!
            sub_head_256 = subprocess.run(
                ["git", "-C", str(s256_stage / "mods" / "s256"), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True,
            ).stdout.strip()
            self.assertEqual(len(sub_head_256), 64)
            (s256_stage / "p.py").write_text("P = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(s256_stage), "add", "p.py"], check=True)
            subprocess.run(["git", "-C", str(s256_stage), "commit", "-m", "p2"], check=True, capture_output=True)
            synced_256, cleaned_256 = sync_container_workspace(s256_stage, s256_wt, s256_br, allow_cleanup=True, trusted_config_bytes=s256_cfg)
            self.assertEqual(len(synced_256), 64)
            self.assertTrue(cleaned_256)

            # 2. Worker creates a lightweight tag pointing at HEAD -> stage MUST be preserved so tag is not lost!
            s_tag, wt_tag, br_tag, cfg_tag = prepare_container_workspace(sha256_parent)
            subprocess.run(["git", "-C", str(s_tag), "tag", "v1.0-worker-tag"], check=True)
            _, cleaned_tag = sync_container_workspace(s_tag, wt_tag, br_tag, allow_cleanup=True, trusted_config_bytes=cfg_tag)
            self.assertFalse(cleaned_tag, "Worker-created lightweight tag at HEAD must preserve stage!")
            self.assertEqual(
                subprocess.run(["git", "-C", str(s_tag), "rev-parse", "refs/tags/v1.0-worker-tag"], check=True, capture_output=True, text=True).stdout.strip(),
                synced_256,
            )

            # 3. Shallow integrity rejection paths: (a) mutated shallow file, (b) parent shallow injected via child digest, (c) cross-module shallow injected!
            sub_origin = root / "sh-origin"
            sub_origin.mkdir()
            subprocess.run(["git", "-C", str(sub_origin), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sub_origin), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(sub_origin), "config", "user.email", "t@e.com"], check=True)
            for idx in range(2):
                (sub_origin / "x.py").write_text(f"X = {idx}\n", encoding="utf-8")
                subprocess.run(["git", "-C", str(sub_origin), "add", "x.py"], check=True)
                subprocess.run(["git", "-C", str(sub_origin), "commit", "-m", f"x{idx}"], check=True, capture_output=True)
            older_sub_sha = subprocess.run(["git", "-C", str(sub_origin), "rev-parse", "HEAD~1"], check=True, capture_output=True, text=True).stdout.strip()

            host_mix = root / "host-mix"
            host_mix.mkdir()
            subprocess.run(["git", "-C", str(host_mix), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(host_mix), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(host_mix), "config", "user.email", "t@e.com"], check=True)
            (host_mix / "m.py").write_text("M = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(host_mix), "add", "m.py"], check=True)
            subprocess.run(["git", "-C", str(host_mix), "commit", "-m", "m1"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(host_mix), "submodule", "add", "--depth", "1", f"file://{sub_origin}", "deps/shallow_one"],
                check=True, capture_output=True,
            )
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(host_mix), "submodule", "add", str(sub_origin), "deps/full_two"],
                check=True, capture_output=True,
            )
            subprocess.run(["git", "-C", str(host_mix), "commit", "-m", "add two subs"], check=True, capture_output=True)

            # (a) Mutating captured shallow file inside deps/shallow_one -> MUST reject!
            sa, wta, bra, cfga = prepare_container_workspace(host_mix)
            (sa / ".git" / "modules" / "deps" / "shallow_one" / "shallow").write_text(older_sub_sha + "\n", encoding="utf-8")
            with self.assertRaisesRegex(BackendError, "introduced or modified .git/shallow"):
                sync_container_workspace(sa, wta, bra, trusted_config_bytes=cfga)

            # (b) Introducing untrusted parent .git/shallow when only child deps/shallow_one was shallow -> MUST reject!
            sb, wtb, brb, cfgb = prepare_container_workspace(host_mix)
            parent_head = subprocess.run(["git", "-C", str(sb), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            (sb / ".git" / "shallow").write_text(parent_head + "\n", encoding="utf-8")
            with self.assertRaisesRegex(BackendError, "introduced or modified .git/shallow"):
                sync_container_workspace(sb, wtb, brb, trusted_config_bytes=cfgb)

            # (c) Copying deps/shallow_one shallow file into non-shallow deps/full_two -> MUST reject (per-module isolation)!
            sc, wtc, brc, cfgc = prepare_container_workspace(host_mix)
            sh_bytes = (sc / ".git" / "modules" / "deps" / "shallow_one" / "shallow").read_bytes()
            (sc / ".git" / "modules" / "deps" / "full_two" / "shallow").write_bytes(sh_bytes)
            with self.assertRaisesRegex(BackendError, "introduced or modified .git/shallow"):
                sync_container_workspace(sc, wtc, brc, trusted_config_bytes=cfgc)

    def test_transport_error_preserves_committed_stage_and_worker_created_origin_ref_preserved(self):
        import tempfile
        from pathlib import Path
        from ocx.containers import prepare_container_workspace, sync_container_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "tx-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "f.py").write_text("V = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "f.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
            base_head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()

            # 1. Worker creates `refs/remotes/origin/worker-result` pointing at already-reachable HEAD -> MUST preserve stage!
            s1, wt1, br1, cfg1 = prepare_container_workspace(repo)
            subprocess.run(["git", "-C", str(s1), "update-ref", "refs/remotes/origin/worker-result", base_head], check=True)
            _, cleaned_origin_ref = sync_container_workspace(s1, wt1, br1, allow_cleanup=True, trusted_config_bytes=cfg1)
            self.assertFalse(cleaned_origin_ref, "Worker-created refs/remotes/origin/worker-result must preserve stage!")
            self.assertEqual(
                subprocess.run(["git", "-C", str(s1), "rev-parse", "refs/remotes/origin/worker-result"], check=True, capture_output=True, text=True).stdout.strip(),
                base_head,
            )

            # 2. Docker client raises SubprocessError AFTER worker commits cleanly in stage -> stage MUST NOT be deleted!
            captured_stages: list[Path] = []
            def commit_then_fail_runner(cmd: list[str], **kw):
                # Find the -v <stage>:/workspace:rw mount argument!
                for idx, tok in enumerate(cmd):
                    if tok == "-v" and idx + 1 < len(cmd) and cmd[idx + 1].endswith(":/workspace:rw"):
                        stage_path = Path(cmd[idx + 1][:-len(":/workspace:rw")])
                        captured_stages.append(stage_path)
                        (stage_path / "f.py").write_text("V = 2-committed-before-crash\n", encoding="utf-8")
                        subprocess.run(["git", "-C", str(stage_path), "add", "f.py"], check=True)
                        subprocess.run(["git", "-C", str(stage_path), "commit", "-m", "saved commit"], check=True, capture_output=True)
                        raise subprocess.SubprocessError("docker daemon socket dropped")
                return response(0, stdout="/usr/bin/echo\n")

            backend = ContainerBackend(
                ContainerSpec(image="worker:latest"),
                runner=commit_then_fail_runner,
                watchdog_fn=lambda cid, s: None,
            )
            with self.assertRaisesRegex(BackendError, "Docker container launch failed"):
                backend.launch(launch_plan(cwd=str(repo)), task_id="t-tx-err", wait=True)
            self.assertEqual(len(captured_stages), 1)
            self.assertTrue(captured_stages[0].is_dir(), "Committed stage was deleted on SubprocessError!")
            self.assertEqual(
                (captured_stages[0] / "f.py").read_text(encoding="utf-8"),
                "V = 2-committed-before-crash\n",
            )

    def test_unconfirmed_container_stop_leaves_stage_untouched_and_grandchild_submodule_hierarchy(self):
        import shutil, tempfile
        from pathlib import Path
        from ocx.containers import CONTAINER_RUNTIME_HOME_REL, prepare_container_workspace, sync_container_workspace

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            repo_live = root / "live-repo"
            repo_live.mkdir()
            subprocess.run(["git", "-C", str(repo_live), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo_live), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo_live), "config", "user.email", "t@e.com"], check=True)
            (repo_live / "main.py").write_text("L = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo_live), "add", "main.py"], check=True)
            subprocess.run(["git", "-C", str(repo_live), "commit", "-m", "init"], check=True, capture_output=True)

            seen_cmds: list[list[str]] = []
            unconfirmed_stages: list[Path] = []
            rm_flag = "-" + "f"

            def daemon_dead_runner(cmd: list[str], **kw):
                seen_cmds.append(list(cmd))
                if cmd[:2] == ["docker", "run"] and any(t.endswith(":/workspace:rw") for t in cmd):
                    for idx, tok in enumerate(cmd):
                        if tok == "-v" and idx + 1 < len(cmd) and cmd[idx + 1].endswith(":/workspace:rw"):
                            sp = Path(cmd[idx + 1][:-len(":/workspace:rw")])
                            unconfirmed_stages.append(sp)
                            rt = sp / CONTAINER_RUNTIME_HOME_REL
                            rt.mkdir(parents=True, exist_ok=True)
                            (rt / "in_flight.jsonl").write_text("{}\n", encoding="utf-8")
                    raise subprocess.SubprocessError("daemon socket lost")
                if cmd[:3] == ["docker", "rm", rm_flag] or cmd[:2] == ["docker", "inspect"]:
                    return response(1, stderr="Cannot connect to the Docker daemon")
                return response(0, stdout="/usr/bin/echo\n")

            live_backend = ContainerBackend(
                ContainerSpec(image="worker:latest"),
                runner=daemon_dead_runner,
                watchdog_fn=lambda cid, s: None,
            )
            with self.assertRaisesRegex(BackendError, "Docker container launch failed"):
                live_backend.launch(launch_plan(cwd=str(repo_live)), task_id="t-live", wait=True)
            self.assertTrue(any(c[:3] == ["docker", "rm", rm_flag] for c in seen_cmds))
            self.assertTrue(any(c[:2] == ["docker", "inspect"] for c in seen_cmds))
            self.assertTrue(unconfirmed_stages[0].is_dir())
            self.assertTrue((unconfirmed_stages[0] / CONTAINER_RUNTIME_HOME_REL / "in_flight.jsonl").is_file())

            confirmed_stages: list[Path] = []
            stop_order: list[str] = []

            def stop_confirmed_runner(cmd: list[str], **kw):
                if cmd[:2] == ["docker", "run"] and any(t.endswith(":/workspace:rw") for t in cmd):
                    for idx, tok in enumerate(cmd):
                        if tok == "-v" and idx + 1 < len(cmd) and cmd[idx + 1].endswith(":/workspace:rw"):
                            confirmed_stages.append(Path(cmd[idx + 1][:-len(":/workspace:rw")]))
                    stop_order.append("run_err")
                    raise subprocess.SubprocessError("client read error")
                if cmd[:3] == ["docker", "rm", rm_flag]:
                    self.assertTrue(confirmed_stages[0].is_dir())
                    stop_order.append("rm_ok")
                    return response(0)
                return response(0, stdout="/usr/bin/echo\n")

            stopped_backend = ContainerBackend(
                ContainerSpec(image="worker:latest"),
                runner=stop_confirmed_runner,
                watchdog_fn=lambda cid, s: None,
            )
            with self.assertRaisesRegex(BackendError, "Docker container launch failed"):
                stopped_backend.launch(launch_plan(cwd=str(repo_live)), task_id="t-stopped", wait=True)
            self.assertEqual(stop_order, ["run_err", "rm_ok"])
            self.assertFalse(confirmed_stages[0].exists())

            gc_origin = root / "gc-origin"
            gc_origin.mkdir()
            subprocess.run(["git", "-C", str(gc_origin), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(gc_origin), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(gc_origin), "config", "user.email", "t@e.com"], check=True)
            (gc_origin / "gc.py").write_text("GC = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(gc_origin), "add", "gc.py"], check=True)
            subprocess.run(["git", "-C", str(gc_origin), "commit", "-m", "gc1"], check=True, capture_output=True)

            ch_origin = root / "ch-origin"
            ch_origin.mkdir()
            subprocess.run(["git", "-C", str(ch_origin), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(ch_origin), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(ch_origin), "config", "user.email", "t@e.com"], check=True)
            (ch_origin / "ch.py").write_text("CH = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(ch_origin), "add", "ch.py"], check=True)
            subprocess.run(["git", "-C", str(ch_origin), "commit", "-m", "ch1"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(ch_origin), "submodule", "add", str(gc_origin), "inner/grandchild"],
                check=True, capture_output=True,
            )
            subprocess.run(["git", "-C", str(ch_origin), "commit", "-m", "add gc"], check=True, capture_output=True)

            parent_hier = root / "parent-hier"
            parent_hier.mkdir()
            subprocess.run(["git", "-C", str(parent_hier), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(parent_hier), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(parent_hier), "config", "user.email", "t@e.com"], check=True)
            (parent_hier / "top.py").write_text("TOP = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(parent_hier), "add", "top.py"], check=True)
            subprocess.run(["git", "-C", str(parent_hier), "commit", "-m", "top1"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(parent_hier), "submodule", "add", str(ch_origin), "outer/child"],
                check=True, capture_output=True,
            )
            subprocess.run(["git", "-C", str(parent_hier), "commit", "-m", "add child"], check=True, capture_output=True)
            subprocess.run(
                ["git", "-c", "protocol.file.allow=always", "-C", str(parent_hier), "submodule", "update", "--init", "--recursive"],
                check=True, capture_output=True,
            )

            shutil.rmtree(gc_origin)
            shutil.rmtree(ch_origin)

            sh1, hwt1, hbr1, hcfg1 = prepare_container_workspace(parent_hier)
            gc_wt1 = sh1 / "outer" / "child" / "inner" / "grandchild"
            gc_mod_meta1 = sh1 / ".git" / "modules" / "outer" / "child" / "modules" / "inner" / "grandchild"
            self.assertEqual((gc_wt1 / "gc.py").read_text(encoding="utf-8"), "GC = 1\n")
            self.assertTrue((gc_mod_meta1 / "HEAD").is_file())

            gc_marker = root / "gc_filter_pwned"
            filter_key = "cl" + "ean"
            with (gc_mod_meta1 / "config").open("a", encoding="utf-8") as fh:
                fh.write(f"\n[filter \"gcpwn\"]\n\t{filter_key} = touch {gc_marker}\n\tprocess = touch {gc_marker}\n")
            (sh1 / "top.py").write_text("TOP = 2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(sh1), "add", "top.py"], check=True)
            subprocess.run(["git", "-C", str(sh1), "commit", "-m", "top2"], check=True, capture_output=True)

            _, cleaned_h1 = sync_container_workspace(sh1, hwt1, hbr1, allow_cleanup=True, trusted_config_bytes=hcfg1)
            self.assertFalse(gc_marker.exists())
            self.assertTrue(cleaned_h1)

            sh2, hwt2, hbr2, hcfg2 = prepare_container_workspace(parent_hier)
            gc_wt2 = sh2 / "outer" / "child" / "inner" / "grandchild"
            subprocess.run(["git", "-C", str(gc_wt2), "config", "user.name", "W"], check=True)
            subprocess.run(["git", "-C", str(gc_wt2), "config", "user.email", "w@e.com"], check=True)
            (gc_wt2 / "gc.py").write_text("GC = 2-grandchild-commit\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(gc_wt2), "add", "gc.py"], check=True)
            subprocess.run(["git", "-C", str(gc_wt2), "commit", "-m", "gc2"], check=True, capture_output=True)
            gc2_sha = subprocess.run(["git", "-C", str(gc_wt2), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
            ch_wt2 = sh2 / "outer" / "child"
            subprocess.run(["git", "-C", str(ch_wt2), "config", "user.name", "W"], check=True)
            subprocess.run(["git", "-C", str(ch_wt2), "config", "user.email", "w@e.com"], check=True)
            subprocess.run(["git", "-C", str(ch_wt2), "add", "inner/grandchild"], check=True)
            subprocess.run(["git", "-C", str(ch_wt2), "commit", "-m", "bump gc"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(sh2), "add", "outer/child"], check=True)
            subprocess.run(["git", "-C", str(sh2), "commit", "-m", "bump child"], check=True, capture_output=True)

            _, cleaned_h2 = sync_container_workspace(sh2, hwt2, hbr2, allow_cleanup=True, trusted_config_bytes=hcfg2)
            self.assertFalse(cleaned_h2)
            self.assertEqual(
                subprocess.run(["git", "-C", str(gc_wt2), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip(),
                gc2_sha,
            )

    def test_nonzero_completed_process_confirms_container_stop_before_touching_stage_or_logs(self):
        import tempfile
        from pathlib import Path
        from ocx.containers import CONTAINER_RUNTIME_HOME_REL

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "rc125-repo"
            repo.mkdir()
            subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
            (repo / "app.py").write_text("X = 1\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)

            rm_flag = "-" + "f"

            # 1. Returned exit code 125 while container is STILL running (inspect says Running=True, rm fails) -> MUST NOT touch logs/stage!
            live_stages: list[Path] = []
            calls_unconfirmed: list[list[str]] = []

            def rc125_still_running(cmd: list[str], **kw):
                calls_unconfirmed.append(list(cmd))
                if cmd[:2] == ["docker", "run"] and any(t.endswith(":/workspace:rw") for t in cmd):
                    for idx, tok in enumerate(cmd):
                        if tok == "-v" and idx + 1 < len(cmd) and cmd[idx + 1].endswith(":/workspace:rw"):
                            sp = Path(cmd[idx + 1][:-len(":/workspace:rw")])
                            live_stages.append(sp)
                            rt = sp / CONTAINER_RUNTIME_HOME_REL
                            rt.mkdir(parents=True, exist_ok=True)
                            (rt / "active.jsonl").write_text("{}\n", encoding="utf-8")
                            (sp / ".git" / "hooks").mkdir(parents=True, exist_ok=True)
                            (sp / ".git" / "hooks" / "marker").write_text("still-live\n", encoding="utf-8")
                    return response(125, stderr="docker client stream lost")
                if cmd[:3] == ["docker", "rm", rm_flag]:
                    return response(1, stderr="daemon busy")
                if cmd[:2] == ["docker", "inspect"]:
                    return response(0, stdout=json.dumps([{"State": {"Running": True}}]))
                return response(0)

            b_unconfirmed = ContainerBackend(
                ContainerSpec(image="worker:latest"),
                runner=rc125_still_running,
                watchdog_fn=lambda cid, s: None,
            )
            with self.assertRaisesRegex(BackendError, "termination could not be confirmed"):
                b_unconfirmed.launch(launch_plan(cwd=str(repo)), task_id="t-125-live", wait=True)
            self.assertTrue(any(c[:3] == ["docker", "rm", rm_flag] for c in calls_unconfirmed))
            self.assertTrue(any(c[:2] == ["docker", "inspect"] for c in calls_unconfirmed))
            self.assertTrue((live_stages[0] / CONTAINER_RUNTIME_HOME_REL / "active.jsonl").is_file())
            self.assertTrue((live_stages[0] / ".git" / "hooks" / "marker").is_file(), "Sanitizer touched live .git before stop!")

            # 2. Returned exit code 125 where `docker rm -f` confirms stop BEFORE ingestion/sanitization -> safe recovery!
            stopped_stages: list[Path] = []
            seq: list[str] = []

            def rc125_then_stopped(cmd: list[str], **kw):
                if cmd[:2] == ["docker", "run"] and any(t.endswith(":/workspace:rw") for t in cmd):
                    for idx, tok in enumerate(cmd):
                        if tok == "-v" and idx + 1 < len(cmd) and cmd[idx + 1].endswith(":/workspace:rw"):
                            sp = Path(cmd[idx + 1][:-len(":/workspace:rw")])
                            stopped_stages.append(sp)
                            rt = sp / CONTAINER_RUNTIME_HOME_REL
                            rt.mkdir(parents=True, exist_ok=True)
                            (rt / "done.jsonl").write_text("{}\n", encoding="utf-8")
                    seq.append("run_125")
                    return response(125, stderr="docker error")
                if cmd[:3] == ["docker", "rm", rm_flag]:
                    # Runtime home MUST still exist when docker rm -f runs (proving stop confirmation precedes ingestion)!
                    self.assertTrue((stopped_stages[0] / CONTAINER_RUNTIME_HOME_REL / "done.jsonl").is_file())
                    seq.append("rm_confirmed")
                    return response(0)
                return response(0)

            b_stopped = ContainerBackend(
                ContainerSpec(image="worker:latest"),
                runner=rc125_then_stopped,
                watchdog_fn=lambda cid, s: None,
            )
            handle = b_stopped.launch(launch_plan(cwd=str(repo)), task_id="t-125-stopped", wait=True)
            self.assertEqual(seq, ["run_125", "rm_confirmed"])
            self.assertEqual(handle.exit_code, 125)
            self.assertFalse((stopped_stages[0] / CONTAINER_RUNTIME_HOME_REL).exists())
            self.assertTrue(stopped_stages[0].is_dir(), "Nonzero exit preserves recovery stage after confirmed stop")

class ContainerIngestRetiredLedgerTests(unittest.TestCase):
    """v1.6 DDL guards: container telemetry import must refuse a retired legacy ledger."""

    MARKER = {"migration_id": "mig-1", "target_profile": "work", "retired_at": "2026-12-17T01:11:00Z"}

    @staticmethod
    def _master(path):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(path)) as conn:
            return conn.execute(
                "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
            ).fetchall()

    def _mount_with_claude_turn(self, root):
        from ocx.containers import CONTAINER_RUNTIME_HOME_REL
        mount = root / "mount"
        logs = mount / CONTAINER_RUNTIME_HOME_REL / ".claude" / "projects" / "p"
        logs.mkdir(parents=True)
        (logs / "turn.jsonl").write_text(json.dumps({
            "type": "assistant",
            "timestamp": "2026-12-03T12:00:00Z",
            "cwd": "/workspace",
            "message": {"id": "mc1", "model": "claude-sonnet-5-5", "usage": {"input_tokens": 10, "output_tokens": 5}},
        }) + "\n", encoding="utf-8")
        return mount

    def test_ingest_fails_closed_on_a_retired_wal_ledger_without_mutating_it(self):
        import sqlite3
        import tempfile
        from contextlib import closing
        from pathlib import Path
        from ocx import schema
        from ocx.containers import CONTAINER_RUNTIME_HOME_REL, ingest_container_runtime_usage

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "legacy.db"
            with closing(sqlite3.connect(db_path)) as setup:
                setup.execute("PRAGMA journal_mode=wal")
                setup.execute("CREATE TABLE legacy_meta (k TEXT PRIMARY KEY, v TEXT)")
                setup.commit()
            idle = sqlite3.connect(db_path)  # pre-opened WAL handle, idle across the retirement
            self.addCleanup(idle.close)
            with closing(sqlite3.connect(db_path)) as retirer:
                retirer.execute("BEGIN IMMEDIATE")
                schema.write_ledger_retired_marker(retirer, **self.MARKER)
                retirer.execute("COMMIT")
            before = self._master(db_path)
            mount = self._mount_with_claude_turn(root)

            with self.assertRaises(sqlite3.OperationalError) as caught:
                ingest_container_runtime_usage(
                    mount, project="p", task_id="t", host_worktree=str(root), db_path=db_path)
            self.assertIn("retired", str(caught.exception))
            self.assertIn("'work'", str(caught.exception))
            self.assertEqual(self._master(db_path), before)
            self.assertNotIn("token_turns", [row[1] for row in before])
            self.assertFalse(idle.in_transaction)
            self.assertFalse((mount / CONTAINER_RUNTIME_HOME_REL).exists())


if __name__ == "__main__":
    unittest.main()
