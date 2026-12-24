"""Regression tests for test isolation (v16-fix-test-notify-isolation).

Incident 1: review tests inherited the live planner return address, so a test verdict could reach
the real Herdr/tmux pane, the live pending-ping queue, or a real flusher process.
Incident 2: the `evicted-*` hook cases passed `state_path=None`, so they overwrote the live
profile `state.json`.

The tests here run the real fixture families under a simulated "live planner" host and count
every outbound effect that gets through. A negative control (the same tests with isolation
removed) proves the counters can see a leak, so a zero is not vacuous.
"""

from __future__ import annotations

import contextlib
import importlib.util
import inspect
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from ocx import cli, config, hooks, mcp_server, schema
from ocx.workspace_profiles import WorkspaceProfile, activate_workspace_profile
from tests import (
    test_critic_gate_v2_e2e as e2e_module,
    test_mcp_server as mcp_module,
    test_phase7_universal_harness as phase7_module,
    test_v16_cp01_cp02_governance as governance_module,
)
from tests._isolation import (
    HERDR_SOCKET_VARS, ISOLATED_PATH_VARS, LIVE_ADDRESS_VARS, IsolatedTestCase, NotifyIsolation,
    OutboundTransportViolation,
)
from tests.test_phase7_universal_harness import run_evicted_worker_cases

# Review tests of each tracked fixture family that end in a real verdict notification.
FAMILIES: dict[str, tuple[str, ...]] = {
    "test_critic_gate_v2_e2e": (
        "tests.test_critic_gate_v2_e2e.CriticGateV2E2ETests.test_excluded_blocker_downgrade_then_true_delta_approval",
        "tests.test_critic_gate_v2_e2e.CriticGateV2E2ETests.test_timeout_does_not_spend_round_one",
        "tests.test_critic_gate_v2_e2e.CriticGateV2E2ETests.test_zero_cap_force_runs_critic",
    ),
    "test_v16_cp01_cp02_governance": (
        "tests.test_v16_cp01_cp02_governance.CP02CliEndToEndTests."
        "test_scoped_authorization_extends_exactly_one_round_and_needs_fresh_stage1",
        "tests.test_v16_cp01_cp02_governance.R2McpGateTests."
        "test_zero_cap_refuses_without_a_grant_and_records_a_granted_receipt",
        "tests.test_v16_cp01_cp02_governance.R2McpGateTests."
        "test_granted_rounds_route_to_running_until_the_extended_cap",
    ),
    "test_mcp_server": (
        "tests.test_mcp_server.GateToolTests.test_gate_review_runs_mocked_critic_and_persists",
    ),
}

LIVE_PANE, OTHER_LIVE_PANE, LIVE_TMUX_PANE = "w9:p2", "w9:p1", "%7"
LIVE_BASE = {
    "HERDR_PANE_ID": LIVE_PANE, "HERDR_SESSION": "live-herdr", "OCX_PLANNER_SESSION": "live-herdr",
    "TMUX_PANE": LIVE_TMUX_PANE, "TMUX": "/tmp/tmux-live/default,11,0",
}
SCENARIOS = {
    # The planner is the pane that runs the review: a busy planner queues the ping.
    "same-pane": {**LIVE_BASE, "OCX_PLANNER_PANE": LIVE_PANE},
    # The planner is another pane: the ping is typed immediately.
    "other-pane": {**LIVE_BASE, "OCX_PLANNER_PANE": OTHER_LIVE_PANE},
}
STATES = {"busy": "working", "idle": "idle"}


@contextlib.contextmanager
def live_host(scenario: str, state: str):
    """A process that "runs inside a live planner pane": live env, fake pane that is busy or idle.

    The host owns the outer transport, so anything that gets past a test's own isolation is counted
    here instead of reaching a real pane, queue or process.
    """
    with NotifyIsolation() as host:
        host.set_env(**SCENARIOS[scenario])
        for pane in (LIVE_PANE, OTHER_LIVE_PANE, LIVE_TMUX_PANE):
            host.expect_recipient(pane, status=STATES[state])
        with mock.patch.object(cli, "notify_planner_review_verdict",
                               wraps=cli.notify_planner_review_verdict) as cli_notify, \
                mock.patch.object(mcp_server, "notify_planner_review_verdict",
                                  wraps=mcp_server.notify_planner_review_verdict) as mcp_notify:
            host.notifies = (cli_notify, mcp_notify)
            yield host


def notify_calls(host) -> list[mock._Call]:
    return [call for spy in host.notifies for call in spy.call_args_list]


def run_tests(names: tuple[str, ...], *, leaky: bool = False) -> unittest.TestResult:
    """Run real tests by name; `leaky` removes their isolation (negative control only)."""
    suite = unittest.TestSuite()
    for name in names:
        for case in unittest.defaultTestLoader.loadTestsFromName(name):
            if leaky:
                case.run = types.MethodType(lambda self, result=None: unittest.TestCase.run(self, result), case)
            suite.addTest(case)
    result = unittest.TestResult()
    with open(os.devnull, "w") as devnull, contextlib.redirect_stderr(devnull):
        suite.run(result)
    return result


class InheritedLivePlannerEnvTests(unittest.TestCase):
    """All three fixture families, inherited live address, busy and idle recipient: nothing gets out."""

    def assertNothingOutbound(self, host) -> None:
        transport = host.transport
        self.assertEqual(transport.calls, [], "herdr/tmux calls")
        self.assertEqual(transport.deliveries, [], "prompts typed into a live pane")
        self.assertEqual(transport.flusher_spawns, [], "flusher spawns")
        self.assertEqual(transport.queue_writes, [], "pending-queue writes")
        self.assertEqual(transport.violations, [])
        self.assertFalse(host.queue_path.exists(), "live pending queue file")
        self.assertFalse((host.root / "state.json").exists(), "live state.json")

    def test_isolated_families_emit_nothing_for_every_live_address_and_recipient_state(self):
        for family, names in FAMILIES.items():
            for scenario in SCENARIOS:
                for state in STATES:
                    with self.subTest(family=family, scenario=scenario, recipient=state):
                        with live_host(scenario, state) as host:
                            result = run_tests(names)
                            self.assertEqual([(str(t), e) for t, e in result.errors + result.failures], [])
                            self.assertEqual(result.testsRun, len(names))
                            self.assertNothingOutbound(host)
                            # Not vacuous: the notifier ran, and found no planner address to wake.
                            calls = notify_calls(host)
                            self.assertGreaterEqual(len(calls), 1, "the verdict notifier was never reached")
                            self.assertEqual({call.kwargs["planner_pane"] for call in calls}, {""})

    def test_negative_control_without_isolation_the_same_tests_leak(self):
        names = FAMILIES["test_critic_gate_v2_e2e"][:1]
        for scenario in SCENARIOS:
            for state in STATES:
                with self.subTest(scenario=scenario, recipient=state):
                    with live_host(scenario, state) as host:
                        result = run_tests(names, leaky=True)
                        self.assertEqual(result.errors + result.failures, [])
                        transport = host.transport
                        self.assertTrue(transport.calls, "the live pane was contacted")
                        if scenario == "same-pane" and state == "busy":
                            self.assertTrue(transport.queue_writes, "the live queue was written")
                            self.assertTrue(transport.flusher_spawns, "a live flusher was spawned")
                            self.assertEqual(transport.deliveries, [])
                        else:
                            self.assertTrue(transport.deliveries, "a verdict was typed into the live pane")
                            self.assertEqual(transport.queue_writes, [])
                        self.assertEqual({call.kwargs["planner_pane"] for call in notify_calls(host)}
                                         & {LIVE_PANE, OTHER_LIVE_PANE} != set(), True)


FAKE_PANE = "w9:p9"
FAKE_SESSION = "fake-session"
ADDRESS_PATHS = {
    "OCX_PLANNER": {"OCX_PLANNER_PANE": FAKE_PANE, "OCX_PLANNER_SESSION": FAKE_SESSION},
    "HERDR": {"HERDR_PANE_ID": FAKE_PANE, "HERDR_SESSION": FAKE_SESSION},
}


def _review_e2e(case) -> None:
    code, payload, error = case.review()
    case.assertEqual(code, 0, error or payload)


def _review_governance(case) -> None:
    case.verify()
    code, payload, error = case.review()
    case.assertEqual(code, 0, error or payload)


def _review_mcp(case) -> None:
    repo = case.make_repo()
    task = case.dispatch_task(repo)["task"]
    case.commit_change(Path(task["worktree"]), "src/helper.py")
    with mock.patch.object(mcp_server, "run_critic_review",
                           side_effect=lambda t, **kwargs: case.critic_report(t, kwargs)):
        payload, is_error = case.call("pitloop_gate", {"task_id": "task-one", "run_review": True,
                                                       "reviewer": "codex"})
    case.assertFalse(is_error, payload)
    case.assertEqual(payload["state"], "ready_to_merge")


CONTROL_FAMILIES = {
    "test_critic_gate_v2_e2e": (e2e_module.CriticGateV2E2ETests, _review_e2e),
    "test_v16_cp01_cp02_governance": (governance_module.CP02CliEndToEndTests, _review_governance),
    "test_mcp_server": (mcp_module.GateToolTests, _review_mcp),
}


def run_control(family: str, address_path: str, *, disabled: bool):
    """One genuine review with notifications enabled and a fake recipient; return its transport."""
    base, review = CONTROL_FAMILIES[family]

    class Control(base):
        def test_control(self):
            self.isolation.expect_recipient(FAKE_PANE, status="idle")
            self.isolation.set_env(**ADDRESS_PATHS[address_path])
            if disabled:
                self.isolation.set_env(OCX_DISABLE_PLANNER_NOTIFY="1")
            review(self)

    case = Control("test_control")
    result = unittest.TestResult()
    with open(os.devnull, "w") as devnull, contextlib.redirect_stderr(devnull):
        case.run(result)
    return result, case.isolation.transport


class PositiveControlTests(unittest.TestCase):
    """Isolation must not mute real notifications: a genuine review reaches a fake recipient once."""

    def test_genuine_review_delivers_to_the_fake_recipient_exactly_once(self):
        for family in CONTROL_FAMILIES:
            for address_path in ADDRESS_PATHS:
                with self.subTest(family=family, address_path=address_path):
                    result, transport = run_control(family, address_path, disabled=False)
                    self.assertEqual(result.errors + result.failures, [])
                    self.assertEqual(len(transport.deliveries), 1, transport.calls)
                    delivery = transport.deliveries[0]
                    self.assertEqual((delivery["transport"], delivery["pane"]), ("herdr", FAKE_PANE))
                    self.assertIn("[pitloop]", delivery["message"])
                    self.assertIn("R1 APPROVE", delivery["message"])
                    self.assertEqual((transport.flusher_spawns, transport.queue_writes, transport.violations),
                                     ([], [], []))

    def test_disable_flag_suppresses_delivery_on_both_address_paths(self):
        for family in CONTROL_FAMILIES:
            for address_path in ADDRESS_PATHS:
                with self.subTest(family=family, address_path=address_path):
                    result, transport = run_control(family, address_path, disabled=True)
                    self.assertEqual(result.errors + result.failures, [])
                    self.assertEqual((transport.calls, transport.deliveries), ([], []))
                    self.assertEqual((transport.flusher_spawns, transport.queue_writes), ([], []))


class StatePathSentinelTests(unittest.TestCase):
    """The `evicted-*` hook cases must never touch the default profile state.json."""

    SENTINEL = (json.dumps({"tasks": [{"project": "personal", "task_id": "real-live-task",
                                       "state": "running"}]}, indent=2) + "\n").encode()

    @contextlib.contextmanager
    def default_state_path(self, variant: str):
        """Yield the path `default_state_path()` resolves to, holding the sentinel."""
        with NotifyIsolation() as isolation, contextlib.ExitStack() as stack:
            if variant == "state-env":
                path = Path(os.environ["OCX_STATE_PATH"])
            elif variant == "data-dir-fallback":
                os.environ.pop("OCX_STATE_PATH")
                path = schema.DEFAULT_DATA_DIR / "state.json"
            else:
                os.environ.pop("OCX_STATE_PATH")
                home = isolation.root / "profile-home"
                path = home / "state.json"
                stack.enter_context(activate_workspace_profile(WorkspaceProfile(
                    name="personal", match_paths=(), config_path=home / "config.json",
                    models_path=home / "models.toml", db_path=home / "pitloop.db", state_path=path,
                    diagnostics_path=home / "diagnostics.jsonl", override_path=home / "active-override.json",
                )))
            self.assertEqual(schema.default_state_path(), path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(self.SENTINEL)
            case_root = isolation.root / "cases"
            case_root.mkdir()
            yield path, case_root

    VARIANTS = ("state-env", "data-dir-fallback", "active-profile")

    def test_evicted_cases_leave_the_default_state_file_byte_for_byte_unchanged(self):
        for variant in self.VARIANTS:
            with self.subTest(variant=variant), self.default_state_path(variant) as (sentinel, root):
                used = run_evicted_worker_cases(self, root)
                self.assertEqual(sentinel.read_bytes(), self.SENTINEL)
                self.assertEqual([path.name for path in used], [f"evicted-{i}.json" for i in range(4)])
                self.assertNotIn(sentinel, used)
                # Only the last case (no live owner) closes the worker, so only it publishes state.
                tasks = json.loads(used[3].read_text())["tasks"]
                self.assertIn(("demo", "worker"), {(t["project"], t["task_id"]) for t in tasks})

    def test_negative_control_state_path_none_overwrites_the_default_state_file(self):
        for variant in self.VARIANTS:
            with self.subTest(variant=variant), self.default_state_path(variant) as (sentinel, root):
                run_evicted_worker_cases(self, root, state_for=lambda index: None)
                self.assertNotEqual(sentinel.read_bytes(), self.SENTINEL)
                tasks = json.loads(sentinel.read_text())["tasks"]
                self.assertIn(("demo", "worker"), {(t["project"], t["task_id"]) for t in tasks})
                self.assertNotIn("real-live-task", {t["task_id"] for t in tasks})


class IsolationHelperTests(unittest.TestCase):
    """The helper itself: what it strips, where it points, and that it fails hard."""

    def run_inside(self, body, **env):
        class Probe(IsolatedTestCase):
            def test_probe(self):
                body(self)

        result = unittest.TestResult()
        with mock.patch.dict(os.environ, env):
            Probe("test_probe").run(result)
        return result

    def test_live_return_address_and_state_paths_are_replaced_per_test(self):
        live = {name: f"live-{name}" for name in (*LIVE_ADDRESS_VARS, *HERDR_SOCKET_VARS,
                                                    "OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_PROFILE")}
        live.update({name: f"/live/{name}" for name in ISOLATED_PATH_VARS})
        seen = {}

        def body(case):
            root = case.isolation.root
            seen["root"] = root
            for name in (*LIVE_ADDRESS_VARS, *HERDR_SOCKET_VARS, "OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_PROFILE"):
                case.assertNotIn(name, os.environ, name)
            for name in ISOLATED_PATH_VARS:
                case.assertTrue(Path(os.environ[name]).is_relative_to(root), name)
            for resolved in (schema.default_state_path(), schema.default_db_path(), hooks.default_pending_pings_path(),
                             schema.default_diagnostics_path(),
                             Path.home() / ".cache" / "ocx" / "active-override.json"):
                case.assertTrue(resolved.is_relative_to(root), resolved)

        with mock.patch.dict(os.environ, live):
            result = self.run_inside(body)
        self.assertEqual(result.errors + result.failures, [])
        self.assertFalse(seen["root"].exists(), "the per-test directory is removed")

    def test_every_config_setting_is_stripped_or_redirected_under_both_prefixes(self):
        """Every PITLOOP_<k> and OCX_<k> for k in config.SETTINGS is gone or under the test root."""
        live = {f"{prefix}{key}": f"/live/{prefix}{key}" for key in config.SETTINGS for prefix in ("PITLOOP_", "OCX_")}
        seen = {}

        def body(case):
            root = case.isolation.root
            seen["root"] = root
            for key in config.SETTINGS:
                for prefix in ("PITLOOP_", "OCX_"):
                    value = os.environ.get(f"{prefix}{key}")
                    case.assertTrue(value is None or Path(value).is_relative_to(root), f"{prefix}{key}={value}")
                    if value is not None:
                        case.assertNotIn("/live/", value)
            config.check_settings()  # never a SettingConflictError between the two prefixes
            for key in config.SETTINGS:  # nothing live is readable through the unified lookup either
                resolved = config.resolve_setting(key)
                case.assertTrue(not resolved or "/live/" not in resolved, key)

        with mock.patch.dict(os.environ, live):
            result = self.run_inside(body)
        self.assertEqual(result.errors + result.failures, [], result.errors + result.failures)

    def test_a_setting_added_later_is_isolated_without_editing_the_helper(self):
        live = {"PITLOOP_FUTURE_THING": "/live/a", "OCX_FUTURE_THING": "/live/b"}

        def body(case):
            for name in live:
                case.assertNotIn(name, os.environ, name)
            config.check_settings()

        with mock.patch.dict(config.SETTINGS, {"FUTURE_THING": "path"}), mock.patch.dict(os.environ, live):
            result = self.run_inside(body)
        self.assertEqual(result.errors + result.failures, [], result.errors + result.failures)

    def test_environment_is_restored_after_each_test(self):
        before = dict(os.environ)
        self.run_inside(lambda case: case.isolation.set_env(HERDR_PANE_ID="w1:p1"))
        self.assertEqual(dict(os.environ), before)

    def test_unexpected_outbound_calls_fail_the_test(self):
        attempts = {
            "herdr prompt": lambda case: hooks._send_herdr_prompt("w1:p1", "", "hello"),
            "tmux prompt": lambda case: hooks._tmux_send_prompt("%1", "hello", socket="/tmp/tmux-x/default"),
            "queue enqueue": lambda case: hooks.enqueue_pending_planner_ping(
                "w1:p1", "", "hello", queue_path=case.isolation.queue_path),
            "queue file": lambda case: case.isolation.queue_path.write_text("[]"),
            "flusher spawn": lambda case: hooks._spawn_pending_ping_flusher(
                "w1:p1", "", case.isolation.queue_path, os.environ),
        }
        for name, attempt in attempts.items():
            with self.subTest(name):
                result = self.run_inside(attempt)
                self.assertEqual(len(result.failures) + len(result.errors), 1, name)
                self.assertIn("leaked outbound notification effects", (result.failures + result.errors)[0][1])

    def test_a_real_flusher_process_can_never_start(self):
        def body(case):
            with self.assertRaises(OutboundTransportViolation):
                hooks.subprocess.Popen([sys.executable, "-m", "ocx.hooks", "--flush-pings", "--pane", "w1:p1"])

        self.assertEqual(len(self.run_inside(body).failures), 1)  # raised, then reported by teardown

    def test_registered_recipient_is_allowed_and_recorded(self):
        def body(case):
            case.isolation.expect_recipient("w1:p1")
            case.assertTrue(hooks._send_planner_prompt("w1:p1", "s", "hello"))
            case.assertEqual(case.isolation.transport.deliveries[0]["message"], "hello")

        result = self.run_inside(body)
        self.assertEqual(result.errors + result.failures, [])

    def test_every_test_class_in_the_tracked_modules_is_isolated(self):
        for module in (e2e_module, governance_module, mcp_module, phase7_module):
            for name, cls in inspect.getmembers(module, inspect.isclass):
                if issubclass(cls, unittest.TestCase) and cls.__module__ == module.__name__:
                    with self.subTest(module=module.__name__, case=name):
                        self.assertTrue(issubclass(cls, IsolatedTestCase), f"{name} is not isolated")


REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_parallel_runner() -> types.ModuleType:
    """Import scripts/test_parallel.py by path; `scripts` is not a package."""
    spec = importlib.util.spec_from_file_location("parallel_runner", REPO_ROOT / "scripts" / "test_parallel.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# A stand-in test module for a throwaway repository. It reads its environment the way any reader
# might (new setting name first) and writes through every location it was given.
WRITER_PROBE = '''
import os
import unittest
from pathlib import Path

from pitloop import config


class WriterProbe(unittest.TestCase):
    def test_write_through_every_inherited_location(self):
        for name in ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                     "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
            if name in os.environ:
                directory = Path(os.environ[name])
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "probe").write_text(name)
        for suffix in ("DB_PATH", "STATE_PATH"):
            Path(os.environ.get("PITLOOP_" + suffix) or os.environ["OCX_" + suffix]).write_text(suffix)
        config.check_settings()
'''


class ParallelRunnerIsolationTests(unittest.TestCase):
    """scripts/test_parallel.py: nothing from the caller's environment reaches a test worker."""

    POISONED = (
        "PITLOOP_DB_PATH", "PITLOOP_STATE_PATH", "PITLOOP_PROFILE", "PITLOOP_ROLE", "PITLOOP_PLANNER_PANE",
        "PITLOOP_PLANNER_SESSION", "PITLOOP_ROLLOVER_STATE_DIR", "PITLOOP_CONFIG_PATH",
        "PITLOOP_SETTINGS_MIRRORED", "PITLOOP_FUTURE_THING", "OCX_ROLE", "OCX_ROLLOVER_STATE_DIR",
        "HERDR_PANE_ID", "HERDR_SESSION", "HERDR_SOCKET", "TMUX", "TMUX_PANE", "TMUX_TMPDIR",
        "HOME", "TMPDIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
        "XDG_RUNTIME_DIR", "PYTHONPATH",
    )
    # The only names with an isolated prefix that a worker may see, and where each path must point.
    WORKER_PATHS = (
        "HOME", "TMPDIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME",
        "OCX_DB_PATH", "OCX_STATE_PATH", "OCX_DIAGNOSTICS_PATH", "OCX_MODELS_PATH", "OCX_CONFIG_PATH",
        "OCX_ACTIVE_OVERRIDE_PATH", "PITLOOP_PROFILES_PATH",
    )
    WORKER_FLAGS = {"PITLOOP_MAX_PARALLEL_TESTS": "0", "OCX_DISABLE_PLANNER_NOTIFY": "1"}

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory(prefix="pitloop-runner-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name).resolve()
        self.runner = _load_parallel_runner()

    def poisoned_env(self) -> dict[str, str]:
        env = {name: f"/poison/{name}" for name in self.POISONED}
        env.update({f"{prefix}{key}": f"/poison/{prefix}{key}"
                    for key in config.SETTINGS for prefix in ("PITLOOP_", "OCX_")})
        return env

    def assertIsolated(self, env: dict[str, str]) -> None:
        self.assertEqual({name: value for name, value in env.items() if "/poison/" in value}, {})
        prefixed = {name for name in env if name.startswith(("PITLOOP_", "OCX_", "HERDR_", "TMUX", "XDG_"))}
        allowed = {*self.WORKER_PATHS, *self.WORKER_FLAGS} - {"HOME", "TMPDIR"}
        self.assertEqual(prefixed, allowed)
        for name in self.WORKER_PATHS:
            self.assertTrue(Path(env[name]).is_relative_to(self.root), f"{name}={env[name]}")
        self.assertEqual({name: env[name] for name in self.WORKER_FLAGS}, self.WORKER_FLAGS)
        self.assertEqual((env["PYTHONPATH"], env["PYTHONDONTWRITEBYTECODE"], env["PYTHONNOUSERSITE"]),
                         ("src-dir", "1", "1"))
        self.assertTrue(Path(env["HOME"]).is_dir())
        self.assertTrue(Path(env["TMPDIR"]).is_dir())
        config.check_settings(env)  # no PITLOOP_/OCX_ pair conflicts

    def test_worker_env_strips_every_inherited_setting_and_redirects_paths(self):
        base = {**self.poisoned_env(), "PATH": "/kept/bin"}
        before = dict(base)
        env = self.runner._build_worker_env("src-dir", self.root, base)
        self.assertIsolated(env)
        self.assertEqual(env["PATH"], "/kept/bin")
        self.assertEqual(base, before, "the caller's mapping is not modified")

    def test_worker_env_defaults_to_the_process_environment(self):
        with mock.patch.dict(os.environ, self.poisoned_env()):
            env = self.runner._build_worker_env("src-dir", self.root)
        self.assertIsolated(env)

    def run_under_poisoned_parent(self, repo_root: Path, test_file: str) -> tuple[dict[str, object], Path]:
        """Run one module through `_run_module` while os.environ names locations under `caller`."""
        caller = self.root / "caller"
        directories = ("HOME", "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME",
                       "XDG_STATE_HOME", "XDG_RUNTIME_DIR")
        for name in directories:
            (caller / name).mkdir(parents=True)
        poison = {
            **{name: str(caller / name) for name in directories},
            "PITLOOP_DB_PATH": str(caller / "poison.db"),
            "PITLOOP_STATE_PATH": str(caller / "poison-state.json"),
            "PITLOOP_PROFILE": "unknown-profile",
            "PITLOOP_ROLE": "executor",
            "PITLOOP_PLANNER_PANE": "w9:p9",
            "OCX_ROLE": "executor",
            "HERDR_PANE_ID": "w9:p9",
        }
        with mock.patch.dict(os.environ, poison):
            result = self.runner._run_module((str(repo_root), str(REPO_ROOT / "src"), test_file))
        return result, caller

    def assertCallerUntouched(self, caller: Path) -> None:
        self.assertEqual([str(p.relative_to(caller)) for p in caller.rglob("*") if not p.is_dir()], [])

    def test_real_module_passes_under_a_poisoned_parent_environment(self):
        result, caller = self.run_under_poisoned_parent(REPO_ROOT, "test_cli.py")
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertGreater(result["ran"], 0)
        self.assertCallerUntouched(caller)

    def test_a_writing_worker_cannot_reach_any_caller_location(self):
        repo = self.root / "repo"
        (repo / "tests").mkdir(parents=True)
        (repo / "tests" / "test_probe.py").write_text(WRITER_PROBE)
        result, caller = self.run_under_poisoned_parent(repo, "test_probe.py")
        self.assertEqual(result["returncode"], 0, result["stderr"])
        self.assertEqual(result["ran"], 1)
        self.assertCallerUntouched(caller)


if __name__ == "__main__":
    unittest.main()
