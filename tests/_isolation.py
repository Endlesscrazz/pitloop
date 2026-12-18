"""Hermetic isolation for tests that reach planner notifications or profile state.

Why this exists: a test that runs a real review (CLI or MCP) ends in
`notify_planner_review_verdict`. That function reads the planner return address from
the process environment (`OCX_PLANNER_*`, `HERDR_*`, `TMUX_PANE`). When the suite runs
inside a live planner pane, the address is the live one, so a test verdict can reach the
real pane (or the live pending-ping queue, or spawn a real flusher). Separately, any
code that falls back to `default_state_path()` writes the live profile `state.json`.

`IsolatedTestCase` closes both holes for every test that derives from it:

* It strips every planner return-address variable and points every state/config/data
  path at a per-test temporary directory.
* It replaces the outbound transport (`herdr`, `tmux`, flusher spawns, queue writes) with a
  recording fake. Any call that no test asked for is a hard failure at the end of the test.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import tempfile
import sqlite3
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from urllib.parse import unquote

from ocx import config, hooks, schema

SETTING_PREFIXES = ("PITLOOP_", "OCX_")


def setting_env_names() -> tuple[str, ...]:
    """Every `PITLOOP_<k>` and `OCX_<k>` name for each k in `config.SETTINGS`, read at call time.

    A setting added to `config.SETTINGS` later is isolated with no edit here.
    """
    return tuple(f"{prefix}{key}" for key in config.SETTINGS for prefix in SETTING_PREFIXES)


# Every variable that can name the planner pane to wake (or the pane we run in). The `OCX_PLANNER_*`
# names are also covered by `setting_env_names()`; they stay listed for importers of this tuple.
LIVE_ADDRESS_VARS = (
    "HERDR_PANE_ID", "HERDR_SESSION", "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION", "TMUX_PANE", "TMUX",
)
# Herdr socket variables: they let helper code talk to a live Herdr server directly.
HERDR_SOCKET_VARS = ("HERDR_ENV", "HERDR_SOCKET_PATH", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID")
# Removed so a test starts with no ambient profile. Notification toggles and the database path are
# `config.SETTINGS` names and are stripped through `setting_env_names()`; they stay listed here for
# importers of this tuple.
OTHER_STRIPPED_VARS = ("OCX_DISABLE_PLANNER_NOTIFY", "PITLOOP_PROFILE", "OCX_DB_PATH")
# `config.SETTINGS` path settings that are redirected under the per-test root (suffix -> relative path).
# The legacy `OCX_` name is set; the `PITLOOP_` twin is stripped, so the pair never conflicts.
_ISOLATED_SETTING_PATHS = {
    "STATE_PATH": "state.json",
    "CONFIG_PATH": "ocx-config.json",
    "MODELS_PATH": "models.toml",
    "LOGS_DIR": "logs",
    "DIAGNOSTICS_PATH": "diagnostics.jsonl",
}
# Path names outside `config.SETTINGS` that are redirected under the per-test root.
_ISOLATED_OTHER_PATHS = {
    "XDG_CONFIG_HOME": "xdg-config",
    "XDG_DATA_HOME": "xdg-data",
    "XDG_CACHE_HOME": "xdg-cache",
    "PITLOOP_PROFILES_PATH": "profiles.toml",
    "HOME": "home",
}
assert all(key in config.SETTINGS for key in _ISOLATED_SETTING_PATHS), "isolated setting left config.SETTINGS"
# Variables that name live state; each one is pointed at the per-test temporary directory.
ISOLATED_PATH_VARS = (
    *(f"OCX_{key}" for key in _ISOLATED_SETTING_PATHS), *_ISOLATED_OTHER_PATHS,
)
QUEUE_FILENAME = hooks._PENDING_PING_FILENAME


def pane_get_body(pane: str, status: str = "idle", agent: str = "claude") -> dict[str, Any]:
    """The `herdr pane get <pane>` answer exactly as the real producer shapes it (verified live).

    There is no `session` and no `role` field; `terminal_id` and `agent_session` identify the agent.
    """
    return {
        "id": "cli:pane:get",
        "result": {
            "pane": {
                "agent": agent,
                "agent_session": {"agent": agent, "kind": "id", "source": f"herdr:{agent}", "value": "sess-1"},
                "agent_status": status,
                "cwd": "/tmp",
                "label": "planner",
                "pane_id": pane,
                "tab_id": "w1:t1",
                "terminal_id": "term_1",
                "workspace_id": "w1",
            },
            "type": "pane_info",
        },
    }


def verified_runner(inner: Any, status: str = "idle") -> Any:
    """Wrap a prompt runner so the live `pane get` identity check gets a producer-shaped answer.

    Everything else goes to `inner`, so the call-count and argument assertions still see only the prompt.
    """
    def run(command: Any, *args: Any, **keywords: Any) -> Any:
        argv = [os.fsdecode(part) for part in command]
        if argv[-3:-1] == ["pane", "get"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(pane_get_body(argv[-1], status)), "")
        return inner(command, *args, **keywords)

    return run


def ledger_target(database: Any) -> str | None:
    """The real path a `sqlite3.connect` argument names; None for an in-memory or private temp database.

    Handles plain paths and `file:` URIs (with `?mode=ro` and percent escapes).
    """
    text = os.fsdecode(database) if isinstance(database, (str, bytes, os.PathLike)) else str(database)
    if text.startswith("file:"):
        text = unquote(text[len("file:"):].split("?", 1)[0])
        if text.startswith("//"):
            text = text[2:]
    if text in ("", ":memory:"):
        return None
    return os.path.realpath(text)


class LedgerOpenSpy:
    """Stand-in for `sqlite3.connect` that allows ONLY the named ledger files.

    Any other file, even one inside the test's own temporary directory (for example a sentinel default
    ledger), is recorded in `opened` and refused with `sqlite3.OperationalError`, so a test never
    reads a ledger it should not touch and the open is still visible to the assertion.
    """

    def __init__(self, *allowed: Path, real_connect: Any = None) -> None:
        self.allowed = {os.path.realpath(path) for path in allowed}
        self.real_connect = real_connect or sqlite3.connect
        self.opened: list[str] = []

    def __call__(self, database: Any, *args: Any, **keywords: Any) -> Any:
        target = ledger_target(database)
        if target is not None and target not in self.allowed:
            self.opened.append(target)
            raise sqlite3.OperationalError(f"test refused to open a ledger it did not allow: {target}")
        return self.real_connect(database, *args, **keywords)


class OutboundTransportViolation(Exception):
    """An unexpected herdr/tmux call, flusher spawn or queue write (also recorded for teardown)."""


def isolated_path_env(root: Path) -> dict[str, str]:
    """Map each live-state variable to a location under `root`.

    Apply it AFTER stripping `setting_env_names()`: every `PITLOOP_<k>` twin is then absent, so none
    of these `OCX_<k>` values can conflict with an ambient name.
    """
    return {
        **{f"OCX_{key}": str(root / name) for key, name in _ISOLATED_SETTING_PATHS.items()},
        **{name: str(root / relative) for name, relative in _ISOLATED_OTHER_PATHS.items()},
    }


class _SubprocessView:
    """Stands in for the `subprocess` module inside `ocx.hooks`, overriding only some names."""

    def __init__(self, real: Any, **overrides: Any) -> None:
        self._real = real
        self.__dict__.update(overrides)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class NotifyTransport:
    """Records (and fakes) every outbound planner-notification effect.

    Nothing real ever leaves the process: `herdr`/`tmux` runs are answered by a fake, and flusher
    spawns and queue writes are blocked. A recipient must be registered with `expect_recipient`
    before a delivery to it counts as expected; anything else is a violation.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, ...]] = []        # every herdr/tmux argv seen
        self.deliveries: list[dict[str, str]] = []    # prompts typed into an expected recipient
        self.flusher_spawns: list[tuple[str, ...]] = []
        self.queue_writes: list[str] = []
        self.violations: list[str] = []
        self.recipients: dict[str, str] = {}          # pane -> fake agent status ("idle" / "working")
        self._real_run: Any = None

    # -- configuration -----------------------------------------------------------------
    def expect_recipient(self, pane: str, *, status: str = "idle") -> None:
        self.recipients[pane] = status

    # -- classification ----------------------------------------------------------------
    @staticmethod
    def _argv(args: Any) -> list[str]:
        if isinstance(args, (str, bytes, os.PathLike)):
            try:
                return shlex.split(os.fsdecode(args))
            except ValueError:
                return [os.fsdecode(args)]
        return [os.fsdecode(part) for part in args]

    def classify(self, args: Any) -> str | None:
        argv = self._argv(args)
        if not argv:
            return None
        if "--flush-pings" in argv:
            return "flusher"
        name = os.path.basename(argv[0])
        return name if name in ("herdr", "tmux") else None

    def _violate(self, message: str) -> None:
        self.violations.append(message)

    # -- fakes -------------------------------------------------------------------------
    def _answer(self, argv: list[str], returncode: int = 0, stdout: str = "") -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(argv, returncode, stdout, "")

    def _herdr(self, argv: list[str]) -> subprocess.CompletedProcess:
        words = argv[1:]
        if len(words) >= 2 and words[0] == "--session":
            words = words[2:]
        if len(words) == 3 and words[:2] == ["pane", "get"] and words[2] in self.recipients:
            pane = words[2]
            return self._answer(argv, 0, json.dumps(pane_get_body(pane, self.recipients[pane])))
        if len(words) == 4 and words[:2] == ["agent", "prompt"] and words[2] in self.recipients:
            self.deliveries.append({"transport": "herdr", "pane": words[2], "message": words[3]})
            return self._answer(argv)
        self._violate(f"unexpected herdr call: {argv}")
        return self._answer(argv, 1)

    def _tmux(self, argv: list[str]) -> subprocess.CompletedProcess:
        pane = argv[argv.index("-t") + 1] if "-t" in argv and argv.index("-t") + 1 < len(argv) else ""
        if pane in self.recipients:
            if "display-message" in argv:
                return self._answer(argv, 0, f"{pane}\t0\tclaude\n")
            if "send-keys" in argv:
                if "-l" in argv:
                    self.deliveries.append({"transport": "tmux", "pane": pane, "message": argv[-1]})
                return self._answer(argv)
        self._violate(f"unexpected tmux call: {argv}")
        return self._answer(argv, 1)

    def run(self, args: Any, *positional: Any, **keywords: Any) -> Any:
        kind = self.classify(args)
        if kind is None:
            return self._real_run(args, *positional, **keywords)
        argv = self._argv(args)
        self.calls.append(tuple(argv))
        if kind == "flusher":
            self.flusher_spawns.append(tuple(argv))
            self._violate(f"flusher run: {argv}")
            return self._answer(argv, 1)
        return self._herdr(argv) if kind == "herdr" else self._tmux(argv)

    def guarded_popen(self, real_popen: type) -> type:
        transport = self

        class GuardedPopen(real_popen):  # type: ignore[misc, valid-type]
            def __init__(self, args: Any, *positional: Any, **keywords: Any) -> None:
                kind = transport.classify(args)
                if kind is not None:
                    argv = transport._argv(args)
                    transport.calls.append(tuple(argv))
                    if kind == "flusher":
                        transport.flusher_spawns.append(tuple(argv))
                    transport._violate(f"{kind} process spawn: {argv}")
                    raise OutboundTransportViolation(f"{kind} spawn blocked: {argv}")
                super().__init__(args, *positional, **keywords)

        return GuardedPopen

    # -- queue guards ------------------------------------------------------------------
    def guard_enqueue(self, pane_id: str, session: str, message: str, *, queue_path: Path, **_: Any) -> bool:
        self.queue_writes.append(str(queue_path))
        self._violate(f"pending-ping enqueue for {pane_id!r} into {queue_path}")
        return True  # pretend it worked so a leaking caller goes on to spawn its flusher (and is seen)

    def guard_write(self, queue_path: Path, entries: list[dict[str, Any]]) -> None:
        self.queue_writes.append(str(queue_path))
        self._violate(f"pending-ping queue write to {queue_path}")

    def guard_spawn(self, pane_id: str, session: str, queue_path: Path, env: Any) -> None:
        self.flusher_spawns.append(("spawn_pending_ping_flusher", pane_id, session, str(queue_path)))
        self._violate(f"flusher spawn for {pane_id!r}")
        return None


class NotifyIsolation:
    """Context manager: stripped env, per-test paths and a recording transport for one test."""

    __test__ = False  # not a test class, despite the name

    def __init__(self) -> None:
        self._directory = tempfile.TemporaryDirectory(prefix="pitloop-iso-")
        self.root = Path(self._directory.name).resolve()
        self.transport = NotifyTransport()
        self._patches: list[Any] = []

    # -- lifecycle ---------------------------------------------------------------------
    def __enter__(self) -> "NotifyIsolation":
        for name in ("home", "xdg-config", "xdg-data", "xdg-cache", "logs"):
            (self.root / name).mkdir()
        env = mock.patch.dict(os.environ)
        env.start()
        self._patches.append(env)
        # Strip first, then redirect: no ambient `PITLOOP_<k>` / `OCX_<k>` value survives or conflicts.
        for name in (*setting_env_names(), *LIVE_ADDRESS_VARS, *HERDR_SOCKET_VARS, *OTHER_STRIPPED_VARS):
            os.environ.pop(name, None)
        os.environ.update(isolated_path_env(self.root))
        transport = self.transport
        # Only `ocx.hooks` sees the spy. Patching the real `subprocess` module would also break
        # identity checks elsewhere (for example `runner is subprocess.run` in the in-place backend).
        current = hooks.subprocess
        transport._real_run = current.run
        view = _SubprocessView(current, run=transport.run, Popen=transport.guarded_popen(current.Popen))
        for target, attribute, value in (
            (hooks, "subprocess", view),
            (hooks, "enqueue_pending_planner_ping", transport.guard_enqueue),
            (hooks, "_write_pending_entries", transport.guard_write),
            (hooks, "_spawn_pending_ping_flusher", transport.guard_spawn),
            (schema, "DEFAULT_DATA_DIR", self.root / "data"),
            (schema, "DEFAULT_LOGS_DIR", self.root / "logs"),
        ):
            patcher = mock.patch.object(target, attribute, value)
            patcher.start()
            self._patches.append(patcher)
        return self

    def __exit__(self, *exc_info: Any) -> None:
        for patcher in reversed(self._patches):
            patcher.stop()
        self._patches.clear()
        self._directory.cleanup()

    # -- test-facing helpers -----------------------------------------------------------
    def set_env(self, **values: str) -> None:
        """Set variables for the rest of this test (restored when the isolation exits)."""
        os.environ.update(values)

    def expect_recipient(self, pane: str, *, status: str = "idle") -> None:
        self.transport.expect_recipient(pane, status=status)

    @property
    def queue_path(self) -> Path:
        return self.root / QUEUE_FILENAME

    def problems(self) -> list[str]:
        found = list(self.transport.violations)
        if self.queue_path.exists():
            found.append(f"pending-ping queue file exists: {self.queue_path}")
        return found

    def assert_clean(self) -> None:
        found = self.problems()
        if found:
            raise AssertionError("test leaked outbound notification effects:\n  " + "\n  ".join(found))


class IsolatedTestCase(unittest.TestCase):
    """TestCase whose whole lifecycle (setUp, test, cleanups) runs inside a `NotifyIsolation`.

    `self.isolation` is available from the first line of `setUp`. Isolation is applied in `run`,
    so subclasses that override `setUp` without calling `super()` stay isolated.
    """

    isolation: NotifyIsolation

    def run(self, result: unittest.TestResult | None = None) -> unittest.TestResult | None:
        isolation = NotifyIsolation()
        self.isolation = isolation
        # Registered first, so it runs last: after the test's own cleanups, inside the result.
        self.addCleanup(isolation.assert_clean)
        with isolation:
            return super().run(result)
