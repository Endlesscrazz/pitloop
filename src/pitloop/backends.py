"""Select and launch harness plans in panes, subprocesses, or containers."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Mapping, Sequence
import collections
from dataclasses import replace
import io
import json
import os
import re
import selectors
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Literal

from .adapters import _GLOBAL_SETTINGS, build_headless_argv
from .config import SETTINGS, SettingConflictError, canonical_setting_value, check_settings, resolve_setting, setting_disabled, worker_setting_env
from .schema import BackendHandle, LaunchPlan
from .workspace_profiles import worker_profile_env

_HERDR_PROMPT_FLAGS = frozenset({
    "-p", "--print", "-i", "--prompt-interactive", "--prompt", "--message",
    "--query", "--instruction", "--task",
})
_HERDR_BOOL_SWITCHES = frozenset({
    "--read-only", "--readonly", "--restricted", "--isolated", "--offline",
    "--no-network", "--ephemeral", "--strict",
})
_HERDR_KNOWN_VALUE_OPTS = frozenset({
    "--model", "-m", "--effort", "--mode", "--dir", "--cd", "-C", "-s", "-c",
    "--config", "--profile", "--agent", "--project", "--system", "--system-prompt",
    "--append-system-prompt", "--output-format", "--input-format", "--permission-mode",
    "--permission-prompts", "--allowedTools", "--add-dir", "--settings", "--log-file",
}) | _HERDR_PROMPT_FLAGS
_HERDR_PROMPT_EQ_PREFIXES = (
    "--prompt-interactive=", "--prompt=", "--message=", "-i=", "--print=",
)


_SETTING_ENV_NAMES = frozenset(f"PITLOOP_{suffix}" for suffix in SETTINGS) | {"PITLOOP_SETTINGS_MIRRORED"}

# Every global setting in config.SETTINGS (the task-owned ones are written by the launch itself).
_POOL_FORWARDED_SETTINGS = ("DISABLE_PLANNER_NOTIFY", *_GLOBAL_SETTINGS)


def _pool_forwarded_settings(plan_env: Mapping[str, str]) -> dict[str, str]:
    """Resolved global settings to type into a fresh pool shell, under both names.

    The plan's value wins over this process's; a notification disable from either source holds
    (safety wins). Paths are made absolute because the pane starts in its own directory.
    """
    forwarded: dict[str, str] = {}
    for suffix in _POOL_FORWARDED_SETTINGS:
        if SETTINGS[suffix] == "notify_disable":
            value = "1" if any(
                setting_disabled(suffix, source, warn=False) for source in (plan_env, os.environ)
            ) else None
        else:
            # "is None", not "or": an explicit empty path_list in the plan is a value and beats the process.
            value = resolve_setting(suffix, plan_env, warn=False)
            if value is None:
                value = resolve_setting(suffix, os.environ, warn=False)
        if value is None or (not value and SETTINGS[suffix] != "path_list"):
            continue
        if SETTINGS[suffix] == "path":
            value = absolute_path(value)
        elif SETTINGS[suffix] == "path_list":
            value = ":".join(absolute_path(part) for part in value.split(":") if part.strip())
        value = canonical_setting_value(suffix, value)  # toggles as "1"/"0" for legacy readers
        forwarded[f"PITLOOP_{suffix}"] = forwarded[f"OCX_{suffix}"] = value
    marker = worker_setting_env(forwarded).get("PITLOOP_SETTINGS_MIRRORED")
    if marker:
        forwarded["PITLOOP_SETTINGS_MIRRORED"] = marker
    return forwarded


def _checked_setting_env(env: Mapping[str, str]) -> Mapping[str, str]:
    """Return `env` unchanged after proving no PITLOOP_*/OCX_* pair in it conflicts.

    A conflicting pair raises BackendError before the caller launches or sends anything, so a
    worker never starts with two different values for the same setting. The launch plan already
    carries each setting under both names with one value (the CLI builds it with
    `worker_setting_env`).
    """
    try:
        check_settings(env)
    except SettingConflictError as conflict:
        raise BackendError(str(conflict)) from conflict
    return env


class BackendError(RuntimeError):
    """A runtime could not launch the worker."""


class PitloopUnavailableError(BackendError):
    """The `pitloop` executable cannot be found, so nothing may be dispatched."""


MODULE_FALLBACK_ENV = "PITLOOP_ALLOW_MODULE_FALLBACK"


def _pitloop_module_importable(python: str, pythonpath: str | None) -> bool:
    """Return whether `python -m pitloop` can start in a fresh pane-like environment.

    A pane shell does not inherit this process's `sys.path` tweaks, so the probe runs with
    `PYTHONPATH` removed (or set to exactly `pythonpath`) from a neutral working directory.
    """
    import sys
    import tempfile

    probe_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    if pythonpath:
        probe_env["PYTHONPATH"] = pythonpath
    code = (
        "import importlib.util, sys; "
        "sys.exit(0 if importlib.util.find_spec('pitloop.__main__') else 1)"
    )
    try:
        with tempfile.TemporaryDirectory(prefix="pitloop-probe-") as neutral_cwd:
            done = subprocess.run(
                [python, "-c", code], env=probe_env, cwd=neutral_cwd,
                capture_output=True, timeout=20,
            )
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def resolve_pitloop_command(
    *,
    allow_module_fallback: bool | None = None,
    which: Callable[[str], str | None] = shutil.which,
    executable: str | None = None,
    pythonpath: str | None = None,
) -> list[str]:
    """Return the argv prefix that runs Pitloop; never route through `ocx` or `ocx2`.

    Order: `pitloop` on PATH, then a `pitloop` next to the running interpreter, then
    `[python, -m, pitloop]` only when explicitly allowed (argument, or
    PITLOOP_ALLOW_MODULE_FALLBACK=1). The module fallback is validated in a clean,
    pane-like environment first. When `pitloop` imports only with a `PYTHONPATH` (a source
    checkout), that path is forwarded explicitly as an absolute `env PYTHONPATH=...` prefix.
    Raises PitloopUnavailableError otherwise, so callers fail before any dispatch side effect.
    """
    import sys

    found = which("pitloop")
    if found:
        return [str(found)]
    python = executable if executable is not None else sys.executable
    if python:
        sibling = Path(python).parent / "pitloop"
        if sibling.is_file() and os.access(sibling, os.X_OK):
            return [str(sibling)]
    if allow_module_fallback is None:
        allow_module_fallback = (os.environ.get(MODULE_FALLBACK_ENV) or "").strip() == "1"
    if allow_module_fallback and python:
        if _pitloop_module_importable(python, None):
            return [python, "-m", "pitloop"]
        raw_path = pythonpath if pythonpath is not None else os.environ.get("PYTHONPATH", "")
        forwarded = os.pathsep.join(
            os.path.abspath(os.path.expanduser(part)) for part in str(raw_path or "").split(os.pathsep) if part
        )
        if forwarded and _pitloop_module_importable(python, forwarded):
            return ["/usr/bin/env", f"PYTHONPATH={forwarded}", python, "-m", "pitloop"]
        raise PitloopUnavailableError(
            f"{MODULE_FALLBACK_ENV}=1 was set, but 'python -m pitloop' cannot import pitloop in a "
            "clean pane environment (no ambient PYTHONPATH), so the worker was not launched. "
            "Install it (for example: uv tool install pitloop) or put 'pitloop' on PATH. "
            "Pitloop never falls back to the legacy 'ocx' or 'ocx2' commands."
        )
    raise PitloopUnavailableError(
        "The 'pitloop' executable was not found on PATH or next to the Python interpreter, "
        "so the worker was not launched. Install it (for example: uv tool install pitloop) "
        f"or set {MODULE_FALLBACK_ENV}=1 to allow 'python -m pitloop'. "
        "Pitloop never falls back to the legacy 'ocx' or 'ocx2' commands."
    )


class RuntimeBackend(ABC):
    """Execute a launch plan without choosing the coding harness."""

    @property
    @abstractmethod
    def name(self) -> str:
        """Return the runtime name."""
        raise NotImplementedError

    @abstractmethod
    def is_available(self) -> bool:
        """Return whether this runtime can accept a launch."""
        raise NotImplementedError

    @abstractmethod
    def launch(
        self, plan: LaunchPlan, *, task_id: str, wait: bool = False,
    ) -> BackendHandle:
        """Launch the worker and return its runtime identity."""
        raise NotImplementedError


class HerdrBackend(RuntimeBackend):
    """Create a Herdr pane and start its coding harness."""

    name = "herdr"

    def __init__(
        self,
        *,
        runner: Callable[..., Any] = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
        env: Mapping[str, str] | None = None,
        workspace_id: str | None = None,
        session_name: str | None = None,
        mode: Literal["split", "tab"] = "tab",
        direction: Literal["right", "down"] = "right",
        timeout_sec: float = 45.0,
    ) -> None:
        if mode not in ("split", "tab"):
            raise ValueError(f"Unknown Herdr mode: {mode!r}")
        if direction not in ("right", "down"):
            raise ValueError(f"Unknown Herdr direction: {direction!r}")
        self._runner = runner
        self._which = which
        self._env = dict(os.environ if env is None else env)
        self.workspace_id = workspace_id
        self.session_name = session_name
        self.mode = mode
        self.direction = direction
        self.timeout_sec = timeout_sec

    def is_available(self) -> bool:
        if self._which("herdr") is None:
            return False
        if self._env.get("HERDR_ENV") == "1" or self._env.get("HERDR_SOCKET_PATH"):
            return True
        if (self.workspace_id is not None or self.session_name is not None) and self._runner is subprocess.run:
            from .herdr import list_running_sessions

            return bool(list_running_sessions(runner=self._runner))
        return False

    @staticmethod
    def _sanitize_agent_name(task_id: str) -> str:
        agent_name = re.sub(r"[^a-z0-9_-]", "-", task_id.lower())
        if not agent_name or not ("a" <= agent_name[0] <= "z"):
            agent_name = "t-" + agent_name
        return agent_name[:32]

    @staticmethod
    def _parse_pane_id(stdout: str) -> str | None:
        try:
            payload = json.loads(stdout)
        except (ValueError, TypeError):
            return None
        if not isinstance(payload, dict):
            return None
        result = payload.get("result")
        if not isinstance(result, dict):
            return None
        for field_name in ("root_pane", "pane"):
            pane = result.get(field_name)
            pane_id = pane.get("pane_id") if isinstance(pane, dict) else pane
            if isinstance(pane_id, str) and pane_id.strip():
                return pane_id.strip()
        return None

    def _control_env(self, plan: LaunchPlan) -> dict[str, str]:
        merged = dict(plan.env)
        for key in ("HERDR_ENV", "HERDR_SOCKET_PATH", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID", "HERDR_PANE_ID"):
            if key in self._env and key not in merged:
                merged[key] = self._env[key]
        return merged

    def _run(self, command: list[str], plan: LaunchPlan) -> Any:
        try:
            return self._runner(
                command, capture_output=True, text=True, timeout=self.timeout_sec,
                env=self._control_env(plan),
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise BackendError(f"Herdr command failed: {error}") from error

    @staticmethod
    def _failure_reason(result: Any) -> str:
        return (
            (result.stderr or "").strip()
            or (result.stdout or "").strip()
            or f"exit code {result.returncode}"
        )

    def _herdr_prefix(self) -> list[str]:
        if self.session_name:
            return ["herdr", "--session", self.session_name]
        if self._runner is subprocess.run:
            from .herdr import list_running_sessions, resolve_session_for_workspace

            if self.workspace_id is not None:
                owner = resolve_session_for_workspace(self.workspace_id, runner=self._runner)
                if owner:
                    return ["herdr", "--session", owner]
            elif not (self._env.get("HERDR_ENV") == "1" or self._env.get("HERDR_SOCKET_PATH")):
                running = list_running_sessions(runner=self._runner)
                if "work" in running:
                    return ["herdr", "--session", "work"]
                if len(running) == 1:
                    return ["herdr", "--session", running[0]]
        return ["herdr"]

    def launch(
        self, plan: LaunchPlan, *, task_id: str, wait: bool = False,
    ) -> BackendHandle:
        """Start a pane worker across the owning Herdr session and verify liveness."""
        _checked_setting_env(plan.env)  # first: a conflicting pair refuses before any herdr call
        prefix = self._herdr_prefix()
        env_flags = [
            argument
            for name, value in plan.env.items()
            if name.startswith("OCX_") or name in _SETTING_ENV_NAMES
            for argument in ("--env", f"{name}={value}")
        ]
        if self.mode == "tab":
            create_command = [
                *prefix, "tab", "create", "--cwd", plan.cwd,
                "--label", task_id, "--no-focus", *env_flags,
            ]
            if self.workspace_id is not None:
                create_command.extend(("--workspace", self.workspace_id))
        else:
            create_command = [
                *prefix, "pane", "split", "--cwd", plan.cwd,
                "--direction", self.direction, "--no-focus", *env_flags,
            ]
        created = self._run(create_command, plan)
        if created.returncode != 0:
            raise BackendError(
                f"Herdr pane creation failed: {self._failure_reason(created)}"
            )
        pane_id = self._parse_pane_id(created.stdout)
        if pane_id is None:
            raise BackendError("Herdr pane creation returned no valid pane ID.")

        agent_name = self._sanitize_agent_name(task_id)
        # Identify the prompt before splitting; trailing option values may contain newlines too.
        kinds = ["positional"] * len(plan.herdr_args)
        idx = 0
        while idx < len(plan.herdr_args):
            argument = plan.herdr_args[idx]
            if argument == "--":
                kinds[idx] = "bool_flag"
                break
            elif argument in _HERDR_BOOL_SWITCHES:
                kinds[idx] = "bool_flag"
            elif argument in _HERDR_KNOWN_VALUE_OPTS and idx + 1 < len(plan.herdr_args):
                kinds[idx] = "opt_flag"
                kinds[idx + 1] = "opt_val"
                idx += 2
                continue
            elif plan.prompt_text is not None and argument == plan.prompt_text and not any(
                argument == f"{pfx}{plan.prompt_text}" for pfx in _HERDR_PROMPT_EQ_PREFIXES
            ):
                # A known prompt remains positional even when its text looks like an option.
                pass
            elif argument.startswith("-") and "=" in argument:
                kinds[idx] = "opt_eq"
            elif argument in _HERDR_KNOWN_VALUE_OPTS:
                kinds[idx] = "opt_flag"
            elif argument.startswith("-"):
                kinds[idx] = "unknown_flag"
            idx += 1

        prompt_slot: tuple[int, int, str] | None = None
        if plan.herdr_prompt_slot is not None:
            rm_start, rm_end = plan.herdr_prompt_slot
            prompt_val = plan.prompt_text if plan.prompt_text is not None else plan.herdr_args[rm_end - 1]
            prompt_slot = (rm_start, rm_end, prompt_val)
        elif plan.prompt_text is not None:
            for idx, argument in enumerate(plan.herdr_args):
                if kinds[idx] == "opt_eq" and any(
                    argument == f"{pfx}{plan.prompt_text}" for pfx in _HERDR_PROMPT_EQ_PREFIXES
                ):
                    prompt_slot = (idx, idx + 1, plan.prompt_text)
                    break
                if argument != plan.prompt_text:
                    continue
                if idx > 0 and kinds[idx - 1] == "unknown_flag":
                    # An unknown option may require this value; keep both intact.
                    prompt_slot = None
                    break
                if kinds[idx] == "opt_val" and plan.herdr_args[idx - 1] in _HERDR_PROMPT_FLAGS:
                    prompt_slot = (idx - 1, idx + 1, plan.prompt_text)
                    break
                elif kinds[idx] == "positional" and prompt_slot is None:
                    prompt_slot = (idx, idx + 1, plan.prompt_text)
        elif plan.herdr_args:
            last_idx = len(plan.herdr_args) - 1
            last_arg = plan.herdr_args[last_idx]
            if last_arg.startswith(_HERDR_PROMPT_EQ_PREFIXES):
                prompt_slot = (last_idx, last_idx + 1, last_arg.split("=", 1)[1])
            elif len(plan.herdr_args) >= 2:
                if kinds[last_idx] == "opt_val" and plan.herdr_args[last_idx - 1] in _HERDR_PROMPT_FLAGS:
                    prompt_slot = (last_idx - 1, last_idx + 1, last_arg)
                elif kinds[last_idx] == "positional":
                    prompt_slot = (last_idx, last_idx + 1, last_arg)

        start_args = plan.herdr_args
        prompt_to_send = None
        if self._runner is subprocess.run and prompt_slot is not None:
            rm_start, rm_end, prompt_val = prompt_slot
            is_positional_slot = (
                rm_end - rm_start == 1
                and not plan.herdr_args[rm_start].startswith(_HERDR_PROMPT_EQ_PREFIXES)
            )
            if len(prompt_val) > 200 or "\n" in prompt_val or (is_positional_slot and prompt_val.startswith("-")):
                start_args = (*plan.herdr_args[:rm_start], *plan.herdr_args[rm_end:])
                prompt_to_send = prompt_val

        try:
            started = self._run([
                *prefix, "agent", "start", agent_name,
                "--kind", plan.herdr_kind, "--pane", pane_id, "--", *start_args,
            ], plan)
            launch_method = "agent start"
            if started.returncode != 0:
                if self._runner is subprocess.run:
                    existing = self._run([*prefix, "agent", "get", pane_id], plan)
                    if existing.returncode == 0:
                        raise BackendError(
                            f"Agent in pane {pane_id} is blocked on a startup dialog (e.g. folder trust): "
                            f"{self._failure_reason(started)}"
                        )
                fallback = self._run([*prefix, "pane", "run", pane_id, *plan.argv], plan)
                if fallback.returncode != 0:
                    raise BackendError(
                        f"Herdr agent start failed: {self._failure_reason(started)}. "
                        f"Herdr pane run failed: {self._failure_reason(fallback)}"
                    )
                launch_method = "pane run"
            elif prompt_to_send:
                delivered = self._run([*prefix, "agent", "prompt", pane_id, prompt_to_send], plan)
                if delivered.returncode != 0:
                    raise BackendError(
                        f"Herdr agent started in {pane_id}, but prompt delivery failed: "
                        f"{self._failure_reason(delivered)}"
                    )

            if self._runner is subprocess.run:
                probe = self._run([*prefix, "agent", "get", pane_id], plan)
                if probe.returncode != 0:
                    tail = self._run([*prefix, "pane", "read", pane_id, "--lines", "12"], plan)
                    snippet = (tail.stdout or "").strip()
                    detail = snippet if snippet else self._failure_reason(probe)
                    raise BackendError(
                        f"No live {plan.herdr_kind} agent in Herdr pane {pane_id} after launch:\n{detail}"
                    )
        except BackendError:
            if self._runner is subprocess.run:
                try:
                    self._run([*prefix, "pane", "close", pane_id], plan)
                except BackendError:
                    pass
            raise

        return BackendHandle(
            backend=self.name,
            pane_id=pane_id,
            message=f"Started task {task_id} in pane {pane_id} with {launch_method}.",
            # Only an explicitly targeted session is known; never guessed from first-match.
            session=prefix[2] if len(prefix) == 3 else None,
        )

_TMUX_PANE_ID = re.compile(r"^%[0-9]+$")
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TMUX_FORWARD_PREFIXES = ("OCX_", "PITLOOP_")
# Variables tmux itself sets in a pane; a restricted (env -i) worker still needs them to find its pane.
_TMUX_PANE_ENV = ("TMUX", "TMUX_PANE")
# A tmux worker must never inherit another runtime's pane identity (a stale one would
# misroute hooks and pings), so these are unset for every tmux launch.
_HERDR_WORKER_VARS = (
    "HERDR_PANE_ID", "HERDR_SESSION", "HERDR_ENV", "HERDR_SOCKET_PATH",
    "HERDR_WORKSPACE_ID", "HERDR_TAB_ID",
)


def tmux_socket_from_env(env: Mapping[str, str]) -> str:
    """Return the tmux server socket path: the first comma field of $TMUX, or ''."""
    first = str(env.get("TMUX") or "").split(",", 1)[0].strip()
    return first if first.startswith("/") else ""


def make_tmux_address(pane: str, socket: str = "") -> str:
    """Join a pane id and its server socket into one address: `%3@/path/to/socket`.

    Pane ids (`%N`) are only unique per tmux server, so an address that omits the socket
    leaves the owning server unknown.
    """
    pane = (pane or "").strip()
    socket = (socket or "").strip()
    return f"{pane}@{socket}" if pane and socket else pane


def split_tmux_address(address: str) -> tuple[str, str]:
    """Split an address from make_tmux_address into (pane, socket); socket is '' when unknown."""
    pane, _, socket = (address or "").strip().partition("@")
    return pane.strip(), socket.strip()


def tmux_command(socket: str, *args: str) -> list[str]:
    """Build a tmux argv that targets one server explicitly when its socket is known."""
    return ["tmux", *(("-S", socket) if socket else ()), *args]


def tmux_forwarded_env(env: Mapping[str, str]) -> dict[str, str]:
    """Pick the OCX_*/PITLOOP_* variables a tmux pane must receive (new panes do not inherit ours)."""
    return {
        name: str(value)
        for name, value in env.items()
        if name.startswith(_TMUX_FORWARD_PREFIXES) and _ENV_NAME.match(name)
    }


def build_tmux_shell_command(
    plan: LaunchPlan, extra_env: Mapping[str, str] | None = None, *, restricted: bool = False,
) -> str:
    """Return one `sh -c` line that cds, sets the env, and execs the harness.

    Default: the pane keeps the tmux server's environment (minus any HERDR_* identity) and gets
    the OCX_*/PITLOOP_* variables on top. Restricted: `env -i` starts from nothing, so the worker sees exactly the plan's
    scrubbed environment (plus the pane's own TMUX/TMUX_PANE) and never the server's secrets or
    a HERDR_* identity.
    Every value is quoted with shlex.quote, so spaces, quotes, `$`, and newlines stay literal.
    """
    if restricted:
        forwarded = {
            name: str(value) for name, value in _checked_setting_env(plan.env).items()
            if _ENV_NAME.match(name) and name not in _TMUX_PANE_ENV
            and not name.startswith("HERDR_")
        }
    else:
        forwarded = tmux_forwarded_env({**(extra_env or {}), **_checked_setting_env(plan.env)})
    assignments = [f"{name}={shlex.quote(value)}" for name, value in sorted(forwarded.items())]
    if restricted:
        # Expanded by the pane's own sh, before env -i clears the environment.
        assignments.extend(f'"{name}=${name}"' for name in _TMUX_PANE_ENV)
    argv = [shlex.quote(token) for token in plan.argv]
    if restricted:
        clear = "env -i"
    else:
        # Also drop any planner address the tmux server inherited, under both names; plan.env
        # re-applies the resolved one.
        clear = "env " + " ".join(
            f"-u {name}" for name in (
                *_HERDR_WORKER_VARS, "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION",
                "PITLOOP_PLANNER_PANE", "PITLOOP_PLANNER_SESSION",
            ))
    inner = f"cd {shlex.quote(plan.cwd)} && exec {clear} {' '.join([*assignments, *argv])}"
    return f"sh -c {shlex.quote(inner)}"


def list_tmux_panes(
    *, runner: Callable[..., Any] = subprocess.run, timeout_sec: float = 3.0,
    env: Mapping[str, str] | None = None, socket: str = "",
) -> dict[str, tuple[bool, str]] | None:
    """Map every pane id on one tmux server to (alive, server socket path); None if tmux is silent."""
    try:
        result = runner(
            tmux_command(socket, "list-panes", "-a", "-F", "#{pane_id} #{pane_dead} #{socket_path}"),
            capture_output=True, text=True, timeout=timeout_sec,
            **({} if env is None else {"env": dict(env)}),
        )
    except (OSError, subprocess.SubprocessError, BackendError):
        return None
    if result.returncode != 0:
        return None
    panes: dict[str, tuple[bool, str]] = {}
    for line in str(result.stdout or "").splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and _TMUX_PANE_ID.match(parts[0]):
            reported = parts[2].strip() if len(parts) > 2 else ""
            panes[parts[0]] = (parts[1] == "0", reported if reported.startswith("/") else "")
    return panes


def list_tmux_live_pane_ids(
    *, runner: Callable[..., Any] = subprocess.run, timeout_sec: float = 3.0,
    env: Mapping[str, str] | None = None, socket: str = "",
) -> set[str] | None:
    """Return live (not dead) pane ids on one tmux server, or None when tmux cannot answer."""
    panes = list_tmux_panes(runner=runner, timeout_sec=timeout_sec, env=env, socket=socket)
    if panes is None:
        return None
    return {pane for pane, (alive, _socket) in panes.items() if alive}


class TmuxBackend(RuntimeBackend):
    """Start a harness in a new tmux pane (split) or window and verify the pane is alive."""

    name = "tmux"

    def __init__(
        self,
        *,
        runner: Callable[..., Any] = subprocess.run,
        which: Callable[[str], str | None] = shutil.which,
        env: Mapping[str, str] | None = None,
        session_name: str | None = None,
        mode: Literal["split", "window"] = "split",
        direction: Literal["right", "down"] = "right",
        timeout_sec: float = 15.0,
        restricted: bool = False,
    ) -> None:
        if mode not in ("split", "window"):
            raise ValueError(f"Unknown tmux mode: {mode!r}")
        if direction not in ("right", "down"):
            raise ValueError(f"Unknown tmux direction: {direction!r}")
        self._runner = runner
        self._which = which
        self._env = dict(os.environ if env is None else env)
        self.session_name = (session_name or "").strip() or None
        self.mode = mode
        self.direction = direction
        self.timeout_sec = timeout_sec
        self.restricted = restricted
        self.socket = tmux_socket_from_env(self._env)

    def _run(self, command: list[str]) -> Any:
        # Never put the command in an error: it carries the worker's prompt and environment.
        offset = 3 if command[1:2] == ["-S"] else 1
        subcommand = command[offset] if len(command) > offset else "?"
        try:
            return self._runner(
                command, capture_output=True, text=True, timeout=self.timeout_sec, env=self._env,
            )
        except subprocess.TimeoutExpired:
            raise BackendError(
                f"tmux {subcommand} timed out after {self.timeout_sec:g}s"
            ) from None
        except OSError as error:
            raise BackendError(
                f"tmux {subcommand} failed: {error.strerror or type(error).__name__}"
            ) from None
        except subprocess.SubprocessError as error:
            raise BackendError(f"tmux {subcommand} failed: {type(error).__name__}") from None

    @staticmethod
    def _failure_reason(result: Any) -> str:
        return (
            (result.stderr or "").strip()
            or (result.stdout or "").strip()
            or f"exit code {result.returncode}"
        )

    def is_available(self) -> bool:
        if self._which("tmux") is None:
            return False
        if (self._env.get("TMUX") or "").strip():
            return True
        if self.session_name is None:
            return False
        try:
            return self._run(
                tmux_command(self.socket, "has-session", "-t", self.session_name)
            ).returncode == 0
        except BackendError:
            return False

    def _probe(self, address: str) -> tuple[bool, str]:
        """Ask tmux about one pane; return (alive, server socket path or '')."""
        pane, socket = split_tmux_address(address)
        if not _TMUX_PANE_ID.match(pane):
            return False, ""
        try:
            probe = self._run(tmux_command(
                socket or self.socket, "display-message", "-p", "-t", pane,
                "#{pane_id} #{pane_dead} #{socket_path}",
            ))
        except BackendError:
            return False, ""
        if probe.returncode != 0:
            return False, ""
        parts = str(probe.stdout or "").split(None, 2)
        alive = len(parts) >= 2 and parts[0] == pane and parts[1] == "0"
        reported = parts[2].strip() if len(parts) > 2 and parts[2].strip().startswith("/") else ""
        return alive, reported

    def pane_alive(self, address: str) -> bool:
        """Return True when `display-message` finds the pane and it has not exited."""
        return self._probe(address)[0]

    def live_pane_ids(self, socket: str = "") -> set[str] | None:
        """List every live pane on one tmux server (None when tmux cannot answer)."""
        panes = self.list_panes(socket)
        if panes is None:
            return None
        return {pane for pane, (alive, _socket) in panes.items() if alive}

    def list_panes(self, socket: str = "") -> dict[str, tuple[bool, str]] | None:
        """Map each pane id to (alive, socket path) via `list-panes -a` (None when tmux is silent)."""
        return list_tmux_panes(
            runner=lambda command, **kwargs: self._run(command),
            timeout_sec=self.timeout_sec, socket=socket or self.socket,
        )

    def _kill_quietly(self, pane: str, socket: str = "") -> None:
        try:
            self._run(tmux_command(socket or self.socket, "kill-pane", "-t", pane))
        except BackendError:
            pass

    def _create_command(self, plan: LaunchPlan, task_id: str) -> list[str]:
        if self.restricted:
            first = plan.argv[0] if plan.argv else ""
            if first and "/" not in first:
                # env -i drops PATH from the lookup, so pin the harness binary up front.
                resolved = shutil.which(first, path=plan.env.get("PATH") or None)
                if resolved:
                    plan = replace(plan, argv=(resolved, *plan.argv[1:]))
            shell_command = build_tmux_shell_command(plan, restricted=True)
        else:
            # The pane must write back to the same workspace profile's database.
            shell_command = build_tmux_shell_command(plan, worker_profile_env())
        if self.mode == "window":
            label = re.sub(r"[^A-Za-z0-9_.-]", "-", task_id)[:32] or "task"
            command = ["new-window", "-d", "-P", "-F", "#{pane_id}", "-n", label]
        else:
            command = [
                "split-window", "-d", "-P", "-F", "#{pane_id}",
                "-h" if self.direction == "right" else "-v",
            ]
        if self.session_name:
            command.extend(["-t", f"{self.session_name}:"])
        command.extend(["-c", plan.cwd, shell_command])
        return tmux_command(self.socket, *command)

    def launch(
        self, plan: LaunchPlan, *, task_id: str, wait: bool = False,
    ) -> BackendHandle:
        """Create the pane with the forwarded env, then probe it before reporting success."""
        _checked_setting_env(plan.env)  # first: a conflicting pair refuses before any tmux call
        created = self._run(self._create_command(plan, task_id))
        if created.returncode != 0:
            raise BackendError(f"tmux pane creation failed: {self._failure_reason(created)}")
        pane_id = str(created.stdout or "").strip()
        if not _TMUX_PANE_ID.match(pane_id):
            raise BackendError(f"tmux pane creation returned no valid pane ID: {pane_id!r}")
        # From here the pane exists, so any failure must still reach kill-pane.
        problem = ""
        reported_socket = ""
        try:
            alive, reported_socket = self._probe(pane_id)
            if not alive or not (self.socket or reported_socket):
                # display-message failed or could not name the server: ask list-panes instead.
                panes = self.list_panes()
                row = (panes or {}).get(pane_id)
                alive = bool(row and row[0])
                reported_socket = row[1] if row and row[1] else reported_socket
            if not alive:
                problem = (
                    f"No live {plan.herdr_kind} process in tmux pane {pane_id} after launch "
                    "(the command exited at once, or tmux did not answer in time; "
                    "check the harness binary and its arguments)."
                )
            elif not (self.socket or reported_socket):
                problem = (
                    f"Could not determine which tmux server owns pane {pane_id}; "
                    "a pane id alone is ambiguous across servers, so the launch was cancelled."
                )
        except Exception:
            problem = (
                f"No live {plan.herdr_kind} process in tmux pane {pane_id} after launch "
                "(tmux did not answer in time)."
            )
        if problem:
            self._kill_quietly(pane_id, reported_socket)
            raise BackendError(problem)
        address = make_tmux_address(pane_id, self.socket or reported_socket)
        return BackendHandle(
            backend=self.name,
            pane_id=address,
            message=f"Started task {task_id} in tmux pane {address}.",
        )


# Every time constant used by the opt-in output capture lives here; nothing else in the capture code
# carries a numeric time literal. Callers may override the two that `launch` exposes as parameters.
CAPTURE_TIMERS: dict[str, float] = {
    "poll_interval_sec": 0.05,          # reader select/put and forwarder get granularity
    "post_exit_drain_sec": 0.25,        # cumulative wait for descendants after the worker exits
    "forward_flush_timeout_sec": 2.0,   # cumulative wait for screen forwarding after capture is done
    "reader_join_timeout_sec": 2.0,     # floor for joining the capture readers
    "interrupt_forward_join_sec": 0.2,  # brief forwarder join on the error path
    "reader_join_slack_sec": 1.0,       # added to the drain bound when joining the capture readers
}
_CAPTURE_READ_SIZE = 8192


def _trim_tail(tail: bytearray, chunk: bytes, keep: int) -> None:
    """Append `chunk` to the rolling tail, keeping memory near `keep` bytes (empty when keep is 0)."""
    if keep <= 0:
        tail.clear()
        return
    tail.extend(chunk)
    if len(tail) > keep * 2:
        del tail[:len(tail) - keep]


def _write_chunk(sink: Any, chunk: bytes) -> None:
    """Write one chunk to a forwarding sink; a broken or closed sink never raises.

    A sink with an OS file descriptor is written with `os.write`, never through its buffered writer: a daemon
    forwarder still blocked on a stalled pipe at interpreter exit would hold that writer's lock, and the final
    flush of the standard streams would then abort the process."""
    if sink is None:
        return
    try:
        if getattr(sink, "closed", False):
            return
        fd = None
        fileno = getattr(sink, "fileno", None)
        if callable(fileno):
            try:
                fd = fileno()
            except (io.UnsupportedOperation, AttributeError, TypeError):
                pass  # an in-memory sink has no descriptor; any other error means a broken one
        if isinstance(fd, int) and not isinstance(fd, bool) and fd >= 0:
            view = memoryview(chunk)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    break
                view = view[written:]
            return
        raw = getattr(sink, "buffer", None)
        if raw is not None:
            raw.write(chunk)
            raw.flush()
        else:
            sink.write(chunk.decode("utf-8", errors="replace"))
            sink.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass


def _post_exit_byte_cap(keep: int) -> int:
    """Most bytes a reader takes from one pipe after the worker exited."""
    return max(keep * 4, 262144)


def _forward_queue_memory_bound(max_chunks: int, keep: int) -> int:
    """Most bytes one forwarding queue can hold: `max_chunks` pre-exit chunks, one chunk in the reader's
    hand at exit, and at most the post-exit byte cap of drained bytes (post-exit reads never pass the cap)."""
    return (max_chunks + 1) * _CAPTURE_READ_SIZE + _post_exit_byte_cap(keep)


class _ForwardQueue:
    """One FIFO between a capture reader and its forwarder. Before exit a full queue pauses the reader;
    after exit every chunk is admitted in order (the byte cap on post-exit reads bounds the memory)."""

    def __init__(self, max_chunks: int) -> None:
        self._max_chunks = max(1, max_chunks)
        self._items: collections.deque[bytes] = collections.deque()
        self._cond = threading.Condition()

    def put_pre_exit(
        self, chunk: bytes, exited: threading.Event, cancel_read: threading.Event, poll: float,
    ) -> bool:
        """Wait while the queue is full. Return False when the worker exited or the read was cancelled first."""
        with self._cond:
            while len(self._items) >= self._max_chunks:
                if exited.is_set() or cancel_read.is_set():
                    return False
                self._cond.wait(timeout=poll)
            if cancel_read.is_set():
                return False
            self._items.append(chunk)
            self._cond.notify()
            return True

    def put_post_exit(self, chunk: bytes, cancel_read: threading.Event) -> bool:
        """Admit a chunk without a size check. The only refusal is a cancelled read."""
        with self._cond:
            if cancel_read.is_set():
                return False
            self._items.append(chunk)
            self._cond.notify()
            return True

    def get(self, timeout: float) -> bytes | None:
        """Pop the oldest chunk, or return None when none arrived in time. The lock is free on return."""
        with self._cond:
            if not self._items:
                self._cond.wait(timeout=timeout)
            if not self._items:
                return None
            chunk = self._items.popleft()
            if len(self._items) < self._max_chunks:
                self._cond.notify_all()
        return chunk

    def clear(self) -> None:
        with self._cond:
            self._items.clear()
            self._cond.notify_all()

    def empty(self) -> bool:
        with self._cond:
            return not self._items

    def qsize(self) -> int:
        with self._cond:
            return len(self._items)

    def buffered_bytes(self) -> int:
        with self._cond:
            return sum(len(item) for item in self._items)


def _offer_chunk(
    pending: _ForwardQueue | None, chunk: bytes, exited: threading.Event, cancel_read: threading.Event,
    poll: float,
) -> None:
    """Hand a chunk to the forwarder. Before exit a full queue pauses the reader (OS back-pressure on the
    worker). A chunk already in hand when the worker exits is still admitted, in order."""
    if pending is None:
        return
    if pending.put_pre_exit(chunk, exited, cancel_read, poll):
        return
    if exited.is_set() and not cancel_read.is_set():
        pending.put_post_exit(chunk, cancel_read)


def _drain_after_exit(
    fd: int, selector: selectors.BaseSelector, pending: _ForwardQueue | None, tail: bytearray, keep: int,
    drain_sec: float, cancel_read: threading.Event, poll: float,
) -> None:
    """After the worker exited: read what is already buffered, then wait at most `drain_sec` in total
    (a fixed wall-clock deadline that incoming writes never reset) for descendants still holding the pipe.
    Each read is clamped to `min(8192, byte_cap - total)`, so draining reads up to the exact byte cap and
    never exceeds it."""
    byte_cap = _post_exit_byte_cap(keep)
    total = 0
    at_end = False

    def take() -> bool:
        """Read one chunk. Return False when there is nothing more to read now (EOF or empty pipe)."""
        nonlocal total, at_end
        remaining = byte_cap - total
        if remaining <= 0:
            return False
        try:
            chunk = os.read(fd, min(_CAPTURE_READ_SIZE, remaining))
        except BlockingIOError:
            return False
        except OSError:
            at_end = True
            return False
        if not chunk:
            at_end = True
            return False
        total += len(chunk)
        _trim_tail(tail, chunk, keep)
        if pending is not None:
            pending.put_post_exit(chunk, cancel_read)
        return True

    while total < byte_cap and not cancel_read.is_set() and take():
        pass
    if at_end or total >= byte_cap or drain_sec <= 0:
        return
    deadline = time.monotonic() + drain_sec
    while total < byte_cap and not at_end and not cancel_read.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        if selector.select(timeout=min(poll, remaining)):
            take()


def _capture_reader(
    pipe: Any, pending: _ForwardQueue | None, tail: bytearray, keep: int, exited: threading.Event,
    cancel_read: threading.Event, done: threading.Event, drain_sec: float,
) -> None:
    """Own one worker pipe: keep its rolling tail current on every read, then offer chunks to the forwarder.
    Never touches a forwarding sink."""
    poll = CAPTURE_TIMERS["poll_interval_sec"]
    try:
        try:
            fd = pipe.fileno()
            os.set_blocking(fd, False)
        except (io.UnsupportedOperation, OSError, AttributeError, ValueError, TypeError):
            _read_synthetic(pipe, pending, tail, keep, exited, cancel_read, poll)
            return
        selector = selectors.DefaultSelector()
        try:
            selector.register(fd, selectors.EVENT_READ)
            while not cancel_read.is_set():
                if exited.is_set():
                    _drain_after_exit(fd, selector, pending, tail, keep, drain_sec, cancel_read, poll)
                    return
                if not selector.select(timeout=poll):
                    continue
                try:
                    chunk = os.read(fd, _CAPTURE_READ_SIZE)
                except BlockingIOError:
                    continue
                except OSError:
                    return
                if not chunk:
                    return
                _trim_tail(tail, chunk, keep)
                _offer_chunk(pending, chunk, exited, cancel_read, poll)
        finally:
            selector.close()
    finally:
        done.set()


def _read_synthetic(
    pipe: Any, pending: _ForwardQueue | None, tail: bytearray, keep: int, exited: threading.Event,
    cancel_read: threading.Event, poll: float,
) -> None:
    """Read a stream that has no OS file descriptor, until end of stream or cancel. After exit it reads at
    most the post-exit byte cap, like a real pipe."""
    byte_cap = _post_exit_byte_cap(keep)
    post_total = 0
    while not cancel_read.is_set():
        after_exit = exited.is_set()
        if after_exit and post_total >= byte_cap:
            return
        try:
            chunk = pipe.read(min(_CAPTURE_READ_SIZE, byte_cap - post_total) if after_exit else _CAPTURE_READ_SIZE)
        except (OSError, ValueError):
            return
        if not chunk:
            return
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8", errors="replace")
        if after_exit:
            chunk = chunk[:byte_cap - post_total]  # a text read can encode to more bytes than it asked for
            post_total += len(chunk)
        _trim_tail(tail, chunk, keep)
        _offer_chunk(pending, chunk, exited, cancel_read, poll)


def _forward_worker(
    sink: Any, pending: _ForwardQueue, lock: threading.Lock, reader_done: threading.Event,
    cancel_forward: threading.Event,
) -> None:
    """Write queued chunks to one sink until cancelled, or until the reader is done and the queue is empty."""
    poll = CAPTURE_TIMERS["poll_interval_sec"]
    while not cancel_forward.is_set():
        chunk = pending.get(timeout=poll)
        if chunk is None:
            if reader_done.is_set() and pending.empty():
                return
            continue
        if cancel_forward.is_set():
            return
        with lock:
            _write_chunk(sink, chunk)


def _join_until(threads: Sequence[threading.Thread], budget: float) -> None:
    """Join `threads` within one cumulative wall-clock budget."""
    deadline = time.monotonic() + max(0, budget)
    for thread in threads:
        thread.join(timeout=max(0, deadline - time.monotonic()))


class SubprocessBackend(RuntimeBackend):
    """Start a harness process directly when no terminal runtime is needed."""

    name = "subprocess"

    def __init__(self, *, popen: Callable[..., Any] = subprocess.Popen) -> None:
        self._popen = popen

    def is_available(self) -> bool:
        return True

    def launch(
        self, plan: LaunchPlan, *, task_id: str, wait: bool = False,
        on_launch: Callable[[int | None], None] | None = None,
        capture_output: bool = False,
        forward_stdout: Any = None,
        forward_stderr: Any = None,
        max_capture_bytes: int = 65536,
        max_forward_queue_bytes: int = 262144,
        post_exit_drain_sec: float = CAPTURE_TIMERS["post_exit_drain_sec"],
        forward_flush_timeout: float = CAPTURE_TIMERS["forward_flush_timeout_sec"],
    ) -> BackendHandle:
        """Start the worker; on_launch(pid) runs once it has started, before any wait.

        Output capture is opt-in and applies only when `wait and capture_output`; every other call takes
        the plain path unchanged. A captured launch returns the last `max_capture_bytes` of each stream in
        `handle.stdout` / `handle.stderr` (decoded with replacement) and optionally forwards the live bytes
        to `forward_stdout` / `forward_stderr` (file-like sinks).

        Capture is decoupled from forwarding. One reader thread per worker pipe owns that pipe and never
        touches a sink; a separate forwarder thread per sink drains one FIFO queue. Before the worker exits
        a full queue pauses the reader, so OS pipe back-pressure slows the worker and memory stays bounded.
        The pause starts once `max_forward_queue_bytes` (rounded up to 8192-byte chunks) is queued, and the
        OS pipe buffer fills after that. After the worker exits, every chunk is queued in order and none is
        dropped. The queue then holds at most `(max_chunks + 1) * 8192 + max(4 * max_capture_bytes, 262144)`
        bytes per stream: the rounded forward queue, one chunk in the reader's hand at exit, and the
        post-exit byte cap. Post-exit reads clamp to `min(8192, byte_cap - total)`, so draining reads up to the
        exact byte cap and never exceeds it.

        Permanent stall contract: capture completes independently of screen forwarding. Past
        `forward_flush_timeout`, `launch()` cancels further forwarding, clears unforwarded queued chunks,
        closes the worker pipes and returns the complete capture and the exit code. The caller's own later
        writes to a stalled sink still block; the backend only guarantees that the capture and the exit code
        are returned first. At most two daemon forwarder threads per launch can stay blocked on a wedged
        sink; they hold no lock that a later launch needs (the per-sink locks are local to each launch).
        A live sink that is too slow to drain the post-exit backlog inside `forward_flush_timeout` loses the
        rest of the unforwarded screen output when that timeout expires, as a stalled sink does; the
        capture and the exit code stay complete.
        A worker that floods more than `max_forward_queue_bytes` (rounded up to 8192-byte chunks) plus the OS
        pipe buffer before a stalled sink is released is held by back-pressure, not buffered, so a sink that
        never drains can keep a heavy writer from exiting.

        Descendant flood and tail contract: a worker and its descendants share the same pipe, so a
        descendant that writes more than `max_capture_bytes` can displace earlier worker lines from the
        rolling tail. Capture still ends inside the hard time bound (`post_exit_drain_sec`, counted as one
        wall-clock deadline) and byte bound (`max(4 * max_capture_bytes, 262144)` read after exit) with
        bounded memory. A displaced line is a safe miss: never a hang, never a wrong signal.
        """
        _checked_setting_env(plan.env)  # first: a conflicting pair refuses before the process starts
        if wait and capture_output:
            return self._launch_captured(
                plan, task_id=task_id, on_launch=on_launch,
                forward_stdout=forward_stdout, forward_stderr=forward_stderr,
                max_capture_bytes=max_capture_bytes, max_forward_queue_bytes=max_forward_queue_bytes,
                post_exit_drain_sec=post_exit_drain_sec, forward_flush_timeout=forward_flush_timeout,
            )
        try:
            process = self._popen(
                build_headless_argv(plan), cwd=plan.cwd, env=plan.env,
                start_new_session=not wait, stdin=subprocess.DEVNULL,
            )
        except OSError as error:
            raise BackendError(f"Subprocess launch failed: {error}") from error
        if on_launch is not None:
            on_launch(getattr(process, "pid", None))
        if wait:
            try:
                process.wait()
            except OSError as error:
                raise BackendError(f"Subprocess launch failed: {error}") from error
        return BackendHandle(
            backend=self.name,
            pid=process.pid,
            exit_code=process.returncode if wait else None,
            message=f"{'Finished' if wait else 'Started'} task {task_id} as PID {process.pid}.",
        )

    def _launch_captured(
        self, plan: LaunchPlan, *, task_id: str, on_launch: Callable[[int | None], None] | None,
        forward_stdout: Any, forward_stderr: Any, max_capture_bytes: int, max_forward_queue_bytes: int,
        post_exit_drain_sec: float, forward_flush_timeout: float,
    ) -> BackendHandle:
        """Run the worker to completion while capturing (and optionally forwarding) its output."""
        try:
            process = self._popen(
                build_headless_argv(plan), cwd=plan.cwd, env=plan.env,
                start_new_session=False, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
        except OSError as error:
            raise BackendError(f"Subprocess launch failed: {error}") from error
        keep = max(0, int(max_capture_bytes))
        max_chunks = max(1, (max(1, int(max_forward_queue_bytes)) + _CAPTURE_READ_SIZE - 1) // _CAPTURE_READ_SIZE)
        pipes = {"stdout": getattr(process, "stdout", None), "stderr": getattr(process, "stderr", None)}
        sinks = {"stdout": forward_stdout, "stderr": forward_stderr}
        tails = {name: bytearray() for name in pipes}
        exited, cancel_read, cancel_forward = threading.Event(), threading.Event(), threading.Event()
        reader_done = {name: threading.Event() for name in pipes}
        queues: dict[str, _ForwardQueue] = {}
        sink_locks = {id(sink): threading.Lock() for sink in sinks.values() if sink is not None}  # launch-local
        readers: list[threading.Thread] = []
        forwarders: list[threading.Thread] = []

        def close_pipes() -> None:
            # Close a pipe only once its reader is gone, so a closed fd is never read or reused under it.
            for name, pipe in pipes.items():
                if pipe is None:
                    continue
                if any(t.name == f"pitloop-capture-{name}" and t.is_alive() for t in readers):
                    continue
                try:
                    pipe.close()
                except (OSError, ValueError):
                    pass

        def abort() -> None:
            cancel_read.set()
            cancel_forward.set()
            for pending in queues.values():
                pending.clear()
            try:
                if process.poll() is None:
                    _stop_and_reap(process)
            finally:
                _join_until(readers, CAPTURE_TIMERS["reader_join_timeout_sec"])
                # The first clear woke any reader blocked on a full queue, and that reader may have
                # published one more chunk. Clear again now that no reader is publishing.
                for pending in queues.values():
                    pending.clear()
                close_pipes()
                _join_until(forwarders, CAPTURE_TIMERS["interrupt_forward_join_sec"])

        if on_launch is not None:
            try:
                on_launch(getattr(process, "pid", None))
            except BaseException:
                abort()
                raise
        try:
            for name, pipe in pipes.items():
                if pipe is None:
                    continue
                sink = sinks[name]
                if sink is not None:
                    queues[name] = _ForwardQueue(max_chunks)
                reader = threading.Thread(
                    target=_capture_reader, name=f"pitloop-capture-{name}", daemon=True,
                    args=(pipe, queues.get(name), tails[name], keep, exited, cancel_read,
                          reader_done[name], post_exit_drain_sec),
                )
                readers.append(reader)
                reader.start()
                if sink is not None:
                    forwarder = threading.Thread(
                        target=_forward_worker, name=f"pitloop-forward-{name}", daemon=True,
                        args=(sink, queues[name], sink_locks[id(sink)], reader_done[name], cancel_forward),
                    )
                    forwarders.append(forwarder)
                    forwarder.start()
            process.wait()
            exited.set()
            _join_until(
                readers,
                max(CAPTURE_TIMERS["reader_join_timeout_sec"],
                    max(0, post_exit_drain_sec) + CAPTURE_TIMERS["reader_join_slack_sec"]),
            )
            cancel_read.set()  # a reader that outlived its bound stops at its next poll
            close_pipes()
            _join_until(forwarders, forward_flush_timeout)
            if any(t.is_alive() for t in forwarders):
                cancel_forward.set()
                for pending in queues.values():
                    pending.clear()
        except OSError as error:
            abort()
            raise BackendError(f"Subprocess launch failed: {error}") from error
        except BaseException:
            abort()
            raise

        def decoded(name: str) -> str:
            return bytes(tails[name][-keep:]).decode("utf-8", errors="replace") if keep > 0 else ""

        return BackendHandle(
            backend=self.name,
            pid=process.pid,
            exit_code=process.returncode,
            message=f"Finished task {task_id} as PID {process.pid}.",
            stdout=decoded("stdout"),
            stderr=decoded("stderr"),
        )


def _stop_and_reap(process: Any, *, grace_sec: float = 5.0) -> None:
    """Terminate a started child (kill it after `grace_sec`) and wait for it, so none is left."""
    try:
        process.terminate()
    except (OSError, AttributeError):
        pass
    try:
        process.wait(timeout=grace_sec)
        return
    except subprocess.TimeoutExpired:
        pass
    except (OSError, AttributeError):
        return
    try:
        process.kill()
    except (OSError, AttributeError):
        pass
    try:
        process.wait()
    except (OSError, AttributeError):
        pass


class InPlaceBackend(RuntimeBackend):
    """Run the harness interactively inside the current terminal window (zero new windows)."""

    name = "inplace"

    def __init__(
        self,
        *,
        runner: Callable[..., Any] = subprocess.run,
        isatty: Callable[[], bool] | None = None,
        env: Mapping[str, str] | None = None,
        popen: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        import sys

        self._runner = runner
        self._popen = popen
        self._isatty = isatty or (lambda: bool(sys.stdin.isatty() and sys.stdout.isatty()))
        self._env = dict(os.environ if env is None else env)

    def is_available(self) -> bool:
        return bool(self._isatty())

    def launch(
        self, plan: LaunchPlan, *, task_id: str, wait: bool = True,
        on_launch: Callable[[int | None], None] | None = None,
    ) -> BackendHandle:
        """Run the worker in this terminal; on_launch(pid) runs once it started, before the wait."""
        _checked_setting_env(plan.env)  # first: a conflicting pair refuses before the process starts
        pane_id = (self._env.get("HERDR_PANE_ID") or "").strip() or None
        if on_launch is not None and self._runner is subprocess.run:
            # Start the process ourselves so the launch can be confirmed while it runs.
            try:
                process = self._popen(plan.argv, cwd=plan.cwd, env=plan.env)
            except OSError as error:
                raise BackendError(f"In-place launch failed: {error}") from error
            try:
                on_launch(getattr(process, "pid", None))
            except BaseException:
                # The launch was not confirmed (stale attempt, refused claim, storage error):
                # never leave an unsupervised worker running. Stop and reap it, then re-raise.
                _stop_and_reap(process)
                raise
            try:
                code = process.wait()
            except KeyboardInterrupt:
                process.kill()  # same as subprocess.run on an interrupt
                process.wait()
                code = 130
            return BackendHandle(
                backend=self.name,
                pane_id=pane_id,
                pid=getattr(process, "pid", None),
                exit_code=code,
                message=f"Finished in-place session for {task_id} (exit {code}).",
            )
        try:
            completed = self._runner(plan.argv, cwd=plan.cwd, env=plan.env)
            code = getattr(completed, "returncode", 0)
        except KeyboardInterrupt:
            code = 130
        except OSError as error:
            raise BackendError(f"In-place launch failed: {error}") from error
        if on_launch is not None:
            # An injected runner starts and waits in one call: the earliest confirmation that
            # the launch happened is its return (an OSError above never confirms anything).
            on_launch(None)
        return BackendHandle(
            backend=self.name,
            pane_id=pane_id,
            exit_code=code,
            message=f"Finished in-place session for {task_id} (exit {code}).",
        )



# Idle pool-slot reclaim. A pane is reclaimable only when its agent is parked (done/idle) and
# no live task can still use it. Anything unknown fails closed (never reclaimed).
RECLAIMABLE_AGENT_STATUSES = frozenset({"done", "idle"})
RECLAIMABLE_TASK_STATES = frozenset({"archived", "ready_to_merge"})


def load_pane_task_states(db_path: Path | str | None = None) -> dict[str, list[str]] | None:
    """Map each bound pane id to the states of every task row that references it.

    Returns None when the database cannot be read, so callers fail closed.
    """
    try:
        if db_path is None:
            from .schema import default_db_path

            db_path = default_db_path()
        path = Path(db_path)
        if not path.is_file():
            return None
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        try:
            rows = conn.execute(
                "SELECT herdr_pane_id, state FROM tasks "
                "WHERE herdr_pane_id IS NOT NULL AND herdr_pane_id != ''"
            ).fetchall()
        finally:
            conn.close()
    except (OSError, sqlite3.Error, ValueError):
        return None
    states: dict[str, list[str]] = {}
    for pane_id, state in rows:
        states.setdefault(str(pane_id), []).append(str(state))
    return states


def is_slot_reclaimable(
    slot: Mapping[str, Any],
    pane_task_states: Mapping[str, Sequence[str]] | None,
    reserved_panes: set[str] | frozenset[str] | None = None,
) -> bool:
    """Return True only for a parked agent pane in a pool tab that no live task owns."""
    if pane_task_states is None:
        return False
    pane_id = str(slot.get("pane_id") or "")
    if not pane_id or not slot.get("tab_id") or not slot.get("session"):
        return False  # not a slot reported from an executor pool tab
    if slot.get("free") is True or slot.get("agent") is None or slot.get("reserved"):
        return False
    if reserved_panes and pane_id in reserved_panes:
        return False
    if str(slot.get("agent_status") or "").strip().lower() not in RECLAIMABLE_AGENT_STATUSES:
        return False  # working, blocked, or unknown: never touch
    return all(state in RECLAIMABLE_TASK_STATES for state in pane_task_states.get(pane_id, ()))


def annotate_reclaimable(
    slots: Iterable[Mapping[str, Any]],
    pane_task_states: Mapping[str, Sequence[str]] | None,
    reserved_panes: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    """Return copies of the slots with a `reclaimable` flag."""
    return [
        {**slot, "reclaimable": is_slot_reclaimable(slot, pane_task_states, reserved_panes)}
        for slot in slots
    ]


def reclaim_idle_pool_slots(
    *,
    pane_task_states: Mapping[str, Sequence[str]] | None = None,
    pane_task_states_fn: Callable[[], Mapping[str, Sequence[str]] | None] | None = None,
    tab_substr: str | None = None,
    session_filter: str | None = None,
    reserved_panes: set[str] | None = None,
    limit: int = 1,
    wait_sec: float = 5.0,
    poll_sec: float = 0.3,
    runner: Callable[..., Any] = subprocess.run,
    sleep: Callable[[float], None] = time.sleep,
    monotonic: Callable[[], float] = time.monotonic,
) -> list[dict[str, Any]]:
    """Send /exit to up to `limit` idle, unowned pool panes and wait briefly for a shell prompt.

    Never closes a pane. Right before /exit the slot is inspected again and, when
    `pane_task_states_fn` is given, the task bindings are re-read from the database. A pane that
    started working, or whose task moved into a live state, is left alone. Unreadable
    bindings (None or an error) always mean "do not reclaim".
    """
    from .herdr import inspect_executor_pool

    def read_states() -> Mapping[str, Sequence[str]] | None:
        if pane_task_states_fn is None:
            return pane_task_states
        try:
            return pane_task_states_fn()
        except Exception:
            return None

    pane_task_states = read_states()
    if pane_task_states is None or limit <= 0:
        return []
    reserved = set(reserved_panes or ())

    def inspect() -> list[dict[str, Any]]:
        return inspect_executor_pool(
            tab_substr=tab_substr, session_filter=session_filter,
            reserved_panes=reserved, runner=runner,
        )

    results: list[dict[str, Any]] = []
    candidates = [s for s in inspect() if is_slot_reclaimable(s, pane_task_states, reserved)]
    for candidate in candidates:
        if len(results) >= limit:
            break
        pane_id = str(candidate["pane_id"])
        session = str(candidate["session"])
        fresh = next(
            (s for s in inspect() if s.get("pane_id") == pane_id and s.get("session") == session), None,
        )
        latest_states = read_states()  # a task may have moved to needs_you/running since the scan
        if fresh is None or not is_slot_reclaimable(fresh, latest_states, reserved):
            results.append({"pane_id": pane_id, "session": session, "reclaimed": False,
                            "reason": "no_longer_reclaimable"})
            continue
        try:
            sent = runner(
                ["herdr", "--session", session, "pane", "run", pane_id, "/exit"],
                capture_output=True, text=True, timeout=5.0,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            results.append({"pane_id": pane_id, "session": session, "reclaimed": False,
                            "reason": f"{type(exc).__name__}: {exc}"})
            continue
        if sent.returncode != 0:
            detail = (sent.stderr or sent.stdout or f"exit {sent.returncode}").strip()
            results.append({"pane_id": pane_id, "session": session, "reclaimed": False, "reason": detail})
            continue
        deadline = monotonic() + max(wait_sec, 0.0)
        ready = False
        while True:
            now_slot = next(
                (s for s in inspect() if s.get("pane_id") == pane_id and s.get("session") == session), None,
            )
            if now_slot is not None and now_slot.get("free") is True:
                ready = True
                break
            if monotonic() >= deadline:
                break
            sleep(poll_sec)
        results.append({"pane_id": pane_id, "session": session, "reclaimed": ready,
                        "reason": "shell_ready" if ready else "exit_sent_shell_not_ready"})
    return results


def absolute_path(value: str) -> str:
    """One path, made absolute against this process's working directory (~ expanded)."""
    return str(Path(value.strip()).expanduser().resolve())


class ExecutorPoolBackend(RuntimeBackend):
    name = "pool"

    def __init__(
        self,
        *,
        tab_substr: str | None = None,
        session_filter: str | None = None,
        reserved_panes: set[str] | None = None,
        ocx_argv_builder: Callable[[str], list[str]] | None = None,
        runner: Callable[..., Any] = subprocess.run,
        timeout_sec: float = 20.0,
        max_panes_per_tab: int = 4,
        auto_split: bool = True,
        reclaim: bool = True,
        pane_task_states_fn: Callable[[], Mapping[str, Sequence[str]] | None] | None = None,
        db_path: Path | str | None = None,
    ) -> None:
        from .herdr import resolve_pool_session, resolve_pool_tab

        self.tab_substr = resolve_pool_tab(tab_substr)
        self.session_filter = resolve_pool_session(session_filter)
        self.reserved_panes = set(reserved_panes or ())
        self._ocx_argv_builder = ocx_argv_builder
        self._runner = runner
        self.timeout_sec = timeout_sec
        self.max_panes_per_tab = max_panes_per_tab
        self.auto_split = auto_split
        self.reclaim = reclaim
        self.db_path = Path(db_path) if db_path is not None else None
        self._pane_task_states_fn = pane_task_states_fn

    def _resolve_db_path(self, plan: LaunchPlan | None) -> Path:
        """Pick the task database: explicit path, the worker's OCX_DB_PATH, ambient env, then default."""
        if self.db_path is not None:
            return self.db_path
        for source in (dict(getattr(plan, "env", None) or {}), os.environ):
            value = str(resolve_setting("DB_PATH", source) or "").strip()
            if value:
                return Path(value).expanduser()
        from .schema import default_db_path

        return default_db_path()

    def _states_loader(self, plan: LaunchPlan | None) -> Callable[[], Mapping[str, Sequence[str]] | None] | None:
        if self._pane_task_states_fn is not None:
            return self._pane_task_states_fn
        # Real runs and explicit db_path read the bindings from SQLite; other injected runners opt in.
        plan_db = str(resolve_setting("DB_PATH", getattr(plan, "env", None) or {}) or "").strip()
        if self.db_path is None and not plan_db and self._runner is not subprocess.run:
            return None
        path = self._resolve_db_path(plan)
        return lambda: load_pane_task_states(path)  # None when missing/unreadable => fail closed

    def reclaim_idle_slots(self, *, limit: int = 1, plan: LaunchPlan | None = None) -> list[dict[str, Any]]:
        """Release idle, unowned pool panes via /exit; returns one result per attempt."""
        loader = self._states_loader(plan)
        if not self.reclaim or loader is None:
            return []
        return reclaim_idle_pool_slots(
            pane_task_states_fn=loader, tab_substr=self.tab_substr, session_filter=self.session_filter,
            reserved_panes=self.reserved_panes, limit=limit, runner=self._runner,
            wait_sec=5.0 if self._runner is subprocess.run else 0.0,
        )

    def is_available(self) -> bool:
        from .herdr import inspect_executor_pool

        return bool(inspect_executor_pool(
            tab_substr=self.tab_substr, session_filter=self.session_filter, runner=self._runner,
        ))

    def launch(
        self, plan: LaunchPlan, *, task_id: str, wait: bool = False,
    ) -> BackendHandle:
        import shlex
        from .herdr import find_free_executor_pool_pane, inspect_executor_pool, split_executor_pool_pane

        # One settings check first: a conflict between the plan and this process's own environment
        # refuses before any pane lookup, reclaim or split, and before the launch line is built.
        _checked_setting_env({**os.environ, **dict(getattr(plan, "env", None) or {})})
        # Resolve Pitloop first: a missing executable must refuse before any pane is touched.
        pitloop_cmd = (
            resolve_pitloop_command(pythonpath=(getattr(plan, "env", None) or {}).get("PYTHONPATH"))
            if self._ocx_argv_builder is None else None
        )

        slot, total = find_free_executor_pool_pane(
            tab_substr=self.tab_substr,
            session_filter=self.session_filter,
            reserved_panes=self.reserved_panes,
            runner=self._runner,
        )
        if slot is None and total > 0 and any(r.get("reclaimed") for r in self.reclaim_idle_slots(plan=plan)):
            slot, total = find_free_executor_pool_pane(
                tab_substr=self.tab_substr,
                session_filter=self.session_filter,
                reserved_panes=self.reserved_panes,
                runner=self._runner,
            )
        if slot is None and total > 0 and self.auto_split:
            slot = split_executor_pool_pane(
                inspect_executor_pool(
                    tab_substr=self.tab_substr, session_filter=self.session_filter,
                    reserved_panes=self.reserved_panes, runner=self._runner,
                ),
                max_panes_per_tab=self.max_panes_per_tab,
                runner=self._runner,
            )
            if slot is not None and self._runner is subprocess.run:
                time.sleep(1.0)  # let the new shell reach its prompt
        if slot is None:
            if total == 0:
                scope = f" in session(s) {self.session_filter!r}" if self.session_filter else ""
                raise BackendError(
                    f"No Herdr tabs matching {self.tab_substr!r}{scope} found "
                    "(set PITLOOP_POOL_TAB or pass --pool-tab to match your executor tab label; "
                    "set PITLOOP_POOL_SESSION or pass --pool-session to scope the Herdr session)."
                )
            raise BackendError(
                f"All {total} executor pool panes in {self.tab_substr!r} are occupied; "
                "release a finished worker pane with /exit or pitloop clean."
            )

        sess = str(slot["session"])
        pane_id = str(slot["pane_id"])
        tab_label = str(slot["tab_label"])
        if self._ocx_argv_builder is not None:
            cmd_tokens = self._ocx_argv_builder(pane_id)
        else:
            cmd_tokens = [*pitloop_cmd, "run", task_id, "--backend", "inplace",
                          "--executor", plan.executor, "--model", plan.model, "--model-resolved"]
        shell_line = " ".join(shlex.quote(tok) for tok in cmd_tokens)
        plan_env = dict(getattr(plan, "env", None) or {})
        # The pane must write back to the same workspace profile's database.
        for name, value in worker_profile_env().items():
            plan_env.setdefault(name, value)
        # Manifests discovered through $PITLOOP_HARNESS_DIR must stay visible inside the pane,
        # or a harness the CLI/MCP accepted would not resolve where the worker launches.
        # Manifests and model aliases must resolve the same in the pane as here: the nested
        # run re-reads models.toml (aliases) and $PITLOOP_HARNESS_DIR (manifests).
        shared_models = (resolve_setting("MODELS_PATH") or "").strip()
        if shared_models and not resolve_setting("MODELS_PATH", plan_env):
            plan_env["OCX_MODELS_PATH"] = shared_models
        shared_harness = (os.environ.get("PITLOOP_HARNESS_DIR") or "").strip()
        if shared_harness:
            plan_env.setdefault("PITLOOP_HARNESS_DIR", shared_harness)
        forwarded = _pool_forwarded_settings(plan_env)  # suppression, storage paths and policy reach the pane
        plan_env.update(forwarded)
        # The pane shell starts in its own working directory: relative paths would resolve
        # against it, not against ours, so forward them as absolute paths.
        if str(plan_env.get("PITLOOP_HARNESS_DIR") or "").strip():
            # default_manifest_dirs() reads $PITLOOP_HARNESS_DIR as ONE directory (not a path
            # list), so it is forwarded as that one directory, made absolute.
            plan_env["PITLOOP_HARNESS_DIR"] = absolute_path(str(plan_env["PITLOOP_HARNESS_DIR"]))
        for path_var in ("PITLOOP_PROFILES_PATH", "OCX_MODELS_PATH", "PITLOOP_MODELS_PATH"):
            if str(plan_env.get(path_var) or "").strip():
                plan_env[path_var] = absolute_path(str(plan_env[path_var]))
        env_prefix = " ".join(
            f"{name}={shlex.quote(str(plan_env[name]))}"
            for name in (
                "OCX_PLANNER_PANE", "OCX_PLANNER_SESSION", "PITLOOP_PLANNER_PANE", "PITLOOP_PLANNER_SESSION",
                "PITLOOP_PROFILE", "PITLOOP_PROFILES_PATH",
                "PITLOOP_HARNESS_DIR", "OCX_MODELS_PATH",
                *sorted(name for name in forwarded if name != "OCX_MODELS_PATH"),
            )
            if name in forwarded or str(plan_env.get(name) or "").strip()  # a forwarded "" is the empty list
        )
        # The nested in-place run binds its pane to exactly this Herdr session (CP03): pane IDs
        # repeat across sessions, so it must never guess the session by first match.
        session_assignment = f"HERDR_SESSION={shlex.quote(sess)}" if sess.strip() else ""
        env_prefix = " ".join(part for part in (session_assignment, env_prefix) if part)
        if env_prefix:
            shell_line = f"{env_prefix} {shell_line}"

        sent = self._runner(
            ["herdr", "--session", sess, "pane", "run", pane_id, shell_line],
            capture_output=True, text=True, timeout=5.0,
        )
        if sent.returncode != 0:
            detail = (sent.stderr or sent.stdout or f"exit {sent.returncode}").strip()
            raise BackendError(f"Failed sending launch to pool pane {pane_id}: {detail}")

        if self._runner is subprocess.run:
            deadline = time.monotonic() + self.timeout_sec
            started_ok = False
            while time.monotonic() < deadline:
                probe = self._runner(
                    ["herdr", "--session", sess, "agent", "get", pane_id],
                    capture_output=True, text=True, timeout=2.0,
                )
                if probe.returncode == 0:
                    started_ok = True
                    break
                time.sleep(0.4)
            if not started_ok:
                tail = self._runner(
                    ["herdr", "--session", sess, "pane", "read", pane_id, "--lines", "10"],
                    capture_output=True, text=True, timeout=2.0,
                )
                snippet = (tail.stdout or "").strip()
                raise BackendError(
                    f"Dispatched into {tab_label} ({pane_id}), but no live {plan.herdr_kind} agent detected within "
                    f"{self.timeout_sec:.0f}s:\n{snippet}"
                )

        return BackendHandle(
            backend=self.name,
            pane_id=pane_id,
            message=f"Started {task_id} in {tab_label} ({pane_id}).",
            session=sess or None,
        )


def select_backend(
    preferred: str = "auto",
    *,
    spawn: bool = False,
    herdr_backend: HerdrBackend | None = None,
    subprocess_backend: SubprocessBackend | None = None,
    inplace_backend: InPlaceBackend | None = None,
    container_backend: RuntimeBackend | None = None,
    tmux_backend: TmuxBackend | None = None,
) -> RuntimeBackend:
    if preferred not in ("auto", "inplace", "pool", "herdr", "tmux", "subprocess", "container"):
        raise ValueError(f"Unknown backend: {preferred!r}")
    if preferred == "tmux":
        tmux = tmux_backend if tmux_backend is not None else TmuxBackend()
        if not tmux.is_available():
            raise BackendError(
                "tmux is unavailable. Run inside a tmux session, pass --tmux-session <name> "
                "for a running session, or select another backend."
            )
        return tmux
    if preferred == "container":
        if container_backend is None:
            from .containers import ContainerBackend

            container_backend = ContainerBackend()
        if not container_backend.is_available():
            raise BackendError(
                "Docker/OrbStack is unavailable. Install Docker or OrbStack and start "
                "its Docker engine, or select the subprocess backend."
            )
        return container_backend
    if preferred == "inplace":
        return inplace_backend if inplace_backend is not None else InPlaceBackend()
    if preferred == "auto" and not spawn and inplace_backend is not None and inplace_backend.is_available():
        return inplace_backend
    if preferred != "subprocess":
        herdr = herdr_backend if herdr_backend is not None else HerdrBackend()
        if herdr.is_available():
            return herdr
        if preferred == "herdr":
            raise BackendError(
                "Herdr is unavailable in this window. Run inside a Herdr pane, pass --herdr-session <name>, "
                "or omit --backend herdr to run in this terminal."
            )
    return subprocess_backend if subprocess_backend is not None else SubprocessBackend()
