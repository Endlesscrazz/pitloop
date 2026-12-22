"""Build symmetric launch plans for replaceable coding harnesses."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
import json
import os
from pathlib import Path
import re
import tempfile
import tomllib
from typing import Any

from .config import SETTINGS, canonical_setting_value, check_settings, resolve_setting, setting_disabled
from .schema import ExecutorKind, LaunchPlan, TaskContract
from .sandbox_browser import (
    attach_sandbox_browser_note, codex_browser_mcp_configured, effective_executor_mcp_allowlist,
)
from .workspace_profiles import worker_profile_env

from .harness_manifests import render_argv_template
from .worktree import resolve_worktree_git_write_paths
from .harnesses import HarnessSpec, resolve_harness_spec, template_sends_model

DEFAULT_CLAUDE_MODEL = "claude-sonnet-5-5"
DEFAULT_CODEX_MODEL = "gpt-6.1-sol"
DEFAULT_AGY_MODEL = "gemini-4-hydrogen-high"
DEFAULT_GEMINI_MODEL = "gemini-2.5-pro"

_MCP_SERVER_NAME = re.compile(r"[A-Za-z0-9_-]+")


def codex_config_toml_path() -> Path:
    """Return `$CODEX_HOME/config.toml` when set, else `~/.codex/config.toml`."""
    codex_home = os.environ.get("CODEX_HOME", "").strip()
    base = Path(codex_home).expanduser() if codex_home else Path.home() / ".codex"
    return base / "config.toml"


def codex_mcp_disable_args(
    allowlist: Sequence[str], *, codex_config_path: Path | None = None,
    browser_mcp_server: str | None = None,
) -> list[str]:
    """Return `-c mcp_servers.<name>.enabled=false` pairs for Codex MCP servers not in `allowlist`.

    An empty allowlist returns nothing, so existing launches are unchanged. A missing, unreadable,
    or invalid Codex config also returns nothing (fail open). Names outside `[A-Za-z0-9_-]+`
    are skipped because they cannot form a safe dotted `-c` key.
    """
    allowed = set(effective_executor_mcp_allowlist(allowlist, browser_mcp_server))
    if not allowed:
        return []
    path = codex_config_path if codex_config_path is not None else codex_config_toml_path()
    try:
        data = tomllib.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return []
    servers = data.get("mcp_servers", {})
    if not isinstance(servers, dict):
        return []
    args: list[str] = []
    for name in sorted(str(key) for key in servers):
        if name in allowed or _MCP_SERVER_NAME.fullmatch(name) is None:
            continue
        args.extend(("-c", f"mcp_servers.{name}.enabled=false"))
    return args


def worktree_git_dir_args(
    cwd: str | Path | None, flag: str, *, existing_dirs_only: bool = True,
    include_packed_refs_locks: bool = True,
) -> tuple[str, ...]:
    """Return repeatable `<flag> <path>` pairs for the Git paths a sandboxed worktree must write.

    Empty for a primary checkout, a missing path, or a non-Git path (see
    `resolve_worktree_git_write_paths`).
    """
    if not cwd:
        return ()
    paths = resolve_worktree_git_write_paths(
        cwd, include_packed_refs_locks=include_packed_refs_locks, existing_dirs_only=existing_dirs_only,
    )
    return tuple(token for path in paths for token in (flag, path))


def model_cli_args(model: str | None) -> tuple[str, ...]:
    """Return `--model <model>` args, or nothing when the model is empty or "auto".

    "auto" means "use the harness CLI's own live default", so the flag is omitted.
    """
    cleaned = (model or "").strip()
    if not cleaned or cleaned.lower() == "auto":
        return ()
    return ("--model", cleaned)


SAFE_ENV_PASSTHROUGH = frozenset({
    "PATH", "HOME", "USER", "SHELL", "TERM", "COLORTERM", "LANG", "LC_ALL",
    "TMPDIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "CODEX_HOME",
    "HERDR_ENV", "HERDR_SOCKET_PATH", "HERDR_WORKSPACE_ID", "HERDR_TAB_ID",
    "HERDR_PANE_ID",
})
SECRET_ENV_PATTERNS = (
    "KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL", "AUTH", "COOKIE",
    "AZURE_", "AWS_", "DATABASE_URL",
)
# Non-secret switches that stop CLI-backed Git credential helpers (such as the Azure CLI) from
# writing command logs and telemetry under a read-only $HOME config dir inside the sandbox.
# They hold no credential; token caches and config dirs stay read-only.
NON_SECRET_CLI_ENV_DEFAULTS = {
    "AZURE_LOGGING_ENABLE_LOG_FILE": "false",
    "AZURE_CORE_COLLECT_TELEMETRY": "false",
}


def _inherited_planner(source: Mapping[str, str]) -> tuple[str, str]:
    """Return (pane, session): an inherited planner address wins over the local pane."""
    existing = (resolve_setting("PLANNER_PANE", source, warn=False) or "").strip()
    if existing:
        return existing, (resolve_setting("PLANNER_SESSION", source, warn=False) or "").strip()
    return (source.get("HERDR_PANE_ID") or "").strip(), (source.get("HERDR_SESSION") or "").strip()


def _restricted_planner_kwargs(restricted: bool, base_env: Mapping[str, str] | None) -> dict[str, str]:
    """Return the planner address for scrubbed (restricted) launches so they can still report back."""
    if not restricted:
        return {}
    pane, session = _inherited_planner(os.environ if base_env is None else base_env)
    if not pane:
        return {}
    return {"planner_pane_id": pane, "planner_session": session}


# Settings that belong to one task or planner address. A worker never inherits them under either
# name: the launch writes its own values (so a parent PITLOOP_TASK_ID cannot meet a child OCX_TASK_ID).
_TASK_OWNED_SETTINGS = ("ROLE", "PROJECT", "TASK_ID", "TIER", "ATTEMPT_ID", "PLANNER_PANE", "PLANNER_SESSION")
# Every other setting is global: it describes the machine or the policy, not one task. The notify
# disable has its own safety-wins rule in build_worker_env.
_GLOBAL_SETTINGS = tuple(
    suffix for suffix in SETTINGS if suffix not in _TASK_OWNED_SETTINGS and suffix != "DISABLE_PLANNER_NOTIFY"
)


def _attempt_marker(value: object) -> str:
    try:
        attempt = int(str(value).strip()) if value is not None else 1
    except ValueError:
        attempt = 1
    return str(attempt if attempt >= 1 else 1)


def build_worker_env(
    contract: TaskContract,
    *,
    base_env: Mapping[str, str] | None = None,
    db_path: Path | None = None,
    state_path: Path | None = None,
    scrub: bool = False,
    offline_packages: bool = False,
    planner_pane_id: str | None = None,
    planner_session: str | None = None,
    attempt_id: int | str | None = None,
) -> dict[str, str]:
    """Copy the chosen environment and replace inherited OCX task markers.

    The launching pane becomes the executor's return address (OCX_PLANNER_PANE) so a
    finished turn can notify the planner that owns the task. OCX_ATTEMPT_ID always names
    the active attempt (default "1" for legacy contracts); an inherited value never leaks.
    """
    source = os.environ if base_env is None else base_env
    # One pure check first, before any filtering: a conflicting pair stops the launch here.
    check_settings(source)
    notify_disabled = setting_disabled("DISABLE_PLANNER_NOTIFY", source, warn=False)
    # Resolve the global settings under either name now, because filtering drops every legacy OCX_*
    # name. A db/state path the caller passes explicitly replaces its own inherited value.
    inherited_globals: dict[str, str] = {}
    for suffix in _GLOBAL_SETTINGS:
        if (suffix == "DB_PATH" and db_path is not None) or (suffix == "STATE_PATH" and state_path is not None):
            continue
        value = resolve_setting(suffix, source, warn=False)
        if value is not None:  # a path_list "" (the empty list) is a value
            inherited_globals[suffix] = canonical_setting_value(suffix, value)  # toggles as "1"/"0"
    rebound = {"PITLOOP_" + suffix for suffix in _TASK_OWNED_SETTINGS}
    if db_path is not None:
        rebound.add("PITLOOP_DB_PATH")
    if state_path is not None:
        rebound.add("PITLOOP_STATE_PATH")
    if scrub:
        worker_env = {
            name: value
            for name, value in source.items()
            if name in SAFE_ENV_PASSTHROUGH
            and not any(pattern in name.upper() for pattern in SECRET_ENV_PATTERNS)
        }
        if offline_packages:
            worker_env.update({
                "npm_config_offline": "true",
                "NPM_CONFIG_OFFLINE": "true",
                "PIP_NO_INDEX": "1",
                "UV_OFFLINE": "1",
            })
    else:
        worker_env = {
            name: value for name, value in source.items()
            if not name.startswith("OCX_") and name not in rebound
        }
    if not scrub:
        # One resolved value under both names, so a legacy-only and a native-only launch give the
        # worker the same configuration. A scrubbed launch keeps its allowlist and carries none.
        for suffix, value in inherited_globals.items():
            worker_env["PITLOOP_" + suffix] = value
            if suffix not in ("DB_PATH", "STATE_PATH"):
                # tests/test_adapters.py pins that no inherited OCX_DB_PATH / OCX_STATE_PATH rides along;
                # those two reach the worker under the PITLOOP_ name, and the child's main() mirrors
                # the legacy name from it.
                worker_env["OCX_" + suffix] = value
        worker_env.pop("PITLOOP_SETTINGS_MIRRORED", None)
        if inherited_globals:
            worker_env["PITLOOP_SETTINGS_MIRRORED"] = ",".join(sorted(inherited_globals))
    if notify_disabled:
        # Suppression survives the launch (even a scrubbed one) under both names.
        worker_env["OCX_DISABLE_PLANNER_NOTIFY"] = worker_env["PITLOOP_DISABLE_PLANNER_NOTIFY"] = "1"
    worker_env.update({
        "OCX_ROLE": "executor",
        "OCX_PROJECT": contract.project,
        "OCX_TASK_ID": contract.task_id,
        "OCX_TIER": str(contract.tier),
        "OCX_ATTEMPT_ID": _attempt_marker(
            attempt_id if attempt_id is not None else getattr(contract, "attempt_id", None)
        ),
    })
    # A scrubbed environment only carries a return address that the caller names
    # explicitly; the inherited allowlist stays exactly as it was. Otherwise an
    # inherited OCX_PLANNER_PANE/SESSION is kept, so a pool pane never replaces the planner.
    pane = (planner_pane_id or "").strip()
    session = (planner_session or "").strip()
    if not pane and not scrub:
        pane, inherited_session = _inherited_planner(source)
        session = session or inherited_session
    if pane:
        worker_env["OCX_PLANNER_PANE"] = pane
        if session:
            worker_env["OCX_PLANNER_SESSION"] = session
    if db_path is not None:
        worker_env["OCX_DB_PATH"] = str(db_path)
    if state_path is not None:
        worker_env["OCX_STATE_PATH"] = str(state_path)
    worker_env.update(worker_profile_env(source))
    # Added after scrubbing, so inherited AZURE_* secrets stay removed under scrub.
    if scrub:
        worker_env.update(NON_SECRET_CLI_ENV_DEFAULTS)
    else:
        for name, value in NON_SECRET_CLI_ENV_DEFAULTS.items():
            worker_env.setdefault(name, value)
    return worker_env


class HarnessAdapter(ABC):
    """Translate a task contract into a harness launch plan."""

    @property
    @abstractmethod
    def kind(self) -> ExecutorKind:
        """Return the harness family."""
        raise NotImplementedError

    @property
    @abstractmethod
    def default_model(self) -> str:
        """Return the model used when the contract has no override."""
        raise NotImplementedError

    @property
    def sends_model(self) -> bool:
        """Whether the launch plan actually passes the model to the CLI (built-ins always do).

        When False, plan.model is only pitloop's label: the CLI runs whatever model it is
        configured with, so identity checks must treat the executed model as unknown.
        """
        return True

    def sends_model_for(self, *, restricted: bool = False) -> bool:
        """Like sends_model, for the template a (possibly --restricted) launch selects."""
        return self.sends_model

    def build_launch_plan(
        self,
        contract: TaskContract,
        *,
        prompt_text: str,
        base_env: Mapping[str, str] | None = None,
        **options: Any,
    ) -> LaunchPlan:
        """Return the command, environment, and working directory.

        Template method: settings are checked ONCE here, before any adapter work (some adapters
        run git in a subprocess when restricted). A conflicting PITLOOP_*/OCX_* pair raises
        SettingConflictError with no subprocess started. Adapters implement _build_launch_plan.
        """
        check_settings(os.environ if base_env is None else base_env)
        return self._build_launch_plan(contract, prompt_text=prompt_text, base_env=base_env, **options)

    @abstractmethod
    def _build_launch_plan(
        self,
        contract: TaskContract,
        *,
        prompt_text: str,
        prompt_path: Path | None = None,
        base_env: Mapping[str, str] | None = None,
        db_path: Path | None = None,
        state_path: Path | None = None,
        effort: str = "high",
        restricted: bool = False,
        attempt_id: int = 1,
        browser_mcp_server: str = "",
    ) -> LaunchPlan:
        """Adapter-specific launch plan (called by build_launch_plan after the settings check)."""
        raise NotImplementedError


class ClaudeAdapter(HarnessAdapter):
    """Build Claude Code commands (full parity by default; optional symmetric restriction)."""

    kind: ExecutorKind = "claude"

    def __init__(self, default_model: str = DEFAULT_CLAUDE_MODEL) -> None:
        self._default_model = default_model

    @property
    def default_model(self) -> str:
        return self._default_model

    def _build_launch_plan(
        self,
        contract: TaskContract,
        *,
        prompt_text: str,
        prompt_path: Path | None = None,
        base_env: Mapping[str, str] | None = None,
        db_path: Path | None = None,
        state_path: Path | None = None,
        effort: str = "high",
        restricted: bool = False,
        attempt_id: int = 1,
        browser_mcp_server: str = "",
    ) -> LaunchPlan:
        prompt_text = attach_sandbox_browser_note(
            prompt_text, restricted=restricted, browser_mcp_server=browser_mcp_server,
        )
        model = self.default_model if contract.model is None else contract.model
        cwd = contract.worktree or contract.repo_root
        # --add-dir is variadic in Claude Code, so the directories go before --effort, which
        # ends the list; they never sit directly before the positional prompt.
        git_dirs = (
            resolve_worktree_git_write_paths(cwd, existing_dirs_only=True) if restricted else ()
        )
        add_dir_args = ("--add-dir", *git_dirs) if git_dirs else ()
        harness_args = (
            *model_cli_args(model), *add_dir_args, "--effort", effort,
            "--permission-mode", "auto",
        )
        prompt_args = (prompt_text,) if prompt_text else ()
        return LaunchPlan(
            executor=self.kind,
            model=model,
            argv=("claude", *harness_args, *prompt_args),
            herdr_prompt_slot=(len(harness_args), len(harness_args) + 1) if prompt_text else None,
            herdr_kind=self.kind,
            herdr_args=(*harness_args, *prompt_args),
            env=build_worker_env(
                contract,
                attempt_id=attempt_id,
                base_env=base_env,
                db_path=db_path,
                state_path=state_path,
                scrub=restricted, **_restricted_planner_kwargs(restricted, base_env),
                offline_packages=restricted,
            ),
            cwd=cwd,
            prompt_path=str(prompt_path) if prompt_path is not None else None,
            prompt_text=prompt_text or None,
        )


class CodexAdapter(HarnessAdapter):
    """Build Codex commands with full capability parity by default (restricted only on opt-in)."""

    kind: ExecutorKind = "codex"
    default_model = DEFAULT_CODEX_MODEL

    def _build_launch_plan(
        self,
        contract: TaskContract,
        *,
        prompt_text: str,
        prompt_path: Path | None = None,
        base_env: Mapping[str, str] | None = None,
        db_path: Path | None = None,
        state_path: Path | None = None,
        effort: str = "high",
        restricted: bool = False,
        mcp_allowlist: Sequence[str] = (),
        codex_config_path: Path | None = None,
        attempt_id: int = 1,
        browser_mcp_server: str = "",
    ) -> LaunchPlan:
        prompt_text = attach_sandbox_browser_note(
            prompt_text, restricted=restricted, browser_mcp_server=browser_mcp_server,
            browser_mcp_available=(codex_browser_mcp_configured(
                browser_mcp_server, codex_config_path=codex_config_path,
            ) if restricted and browser_mcp_server else None),
        )
        model = self.default_model if contract.model is None else contract.model
        cwd = contract.worktree or contract.repo_root
        sandbox_args = (
            ("--sandbox", "workspace-write", *worktree_git_dir_args(
                cwd, "--add-dir", existing_dirs_only=False, include_packed_refs_locks=True,
            ))
            if restricted else ()
        )
        notify_args = ("-c", 'notify=["pitloop", "codex-notify"]')
        mcp_args = tuple(codex_mcp_disable_args(
            mcp_allowlist, codex_config_path=codex_config_path, browser_mcp_server=browser_mcp_server,
        ))
        try:
            local_settings = any(
                (Path(p) / ".codex" / name).exists()
                for p in (cwd, contract.repo_root)
                for name in ("hooks.json", "config.toml")
            )
        except OSError:
            local_settings = True
        hook_args = () if local_settings else ("--dangerously-bypass-hook-trust",)
        harness_args = (*model_cli_args(model), *notify_args, *mcp_args, *sandbox_args, *hook_args)
        prompt_args = (prompt_text,) if prompt_text else ()
        return LaunchPlan(
            executor=self.kind,
            model=model,
            argv=("codex", *harness_args, "--cd", cwd, *prompt_args),
            herdr_prompt_slot=(len(harness_args), len(harness_args) + 1) if prompt_text else None,
            herdr_kind=self.kind,
            herdr_args=(*harness_args, *prompt_args),
            env=build_worker_env(
                contract,
                attempt_id=attempt_id,
                base_env=base_env,
                db_path=db_path,
                state_path=state_path,
                scrub=restricted, **_restricted_planner_kwargs(restricted, base_env),
                offline_packages=restricted,
            ),
            cwd=cwd,
            prompt_path=str(prompt_path) if prompt_path is not None else None,
            prompt_text=prompt_text or None,
        )


class AgyAdapter(HarnessAdapter):
    """Build Antigravity commands with full parity and optional sandbox mode."""

    kind: ExecutorKind = "agy"

    def __init__(self, default_model: str = DEFAULT_AGY_MODEL) -> None:
        self._default_model = default_model

    @property
    def default_model(self) -> str:
        return self._default_model

    def _build_launch_plan(
        self,
        contract: TaskContract,
        *,
        prompt_text: str,
        prompt_path: Path | None = None,
        base_env: Mapping[str, str] | None = None,
        db_path: Path | None = None,
        state_path: Path | None = None,
        effort: str = "high",
        restricted: bool = False,
        attempt_id: int = 1,
        browser_mcp_server: str = "",
    ) -> LaunchPlan:
        prompt_text = attach_sandbox_browser_note(
            prompt_text, restricted=restricted, browser_mcp_server=browser_mcp_server,
        )
        model = self.default_model if contract.model is None else contract.model
        cwd = contract.worktree or contract.repo_root
        sandbox_args = (
            ("--sandbox", *worktree_git_dir_args(cwd, "--add-dir"), "--mode", "accept-edits")
            if restricted else ("--mode", "auto")
        )
        harness_args = (*model_cli_args(model), "--effort", effort, *sandbox_args)
        prompt_args = (f"--prompt-interactive={prompt_text}",) if prompt_text else ()
        return LaunchPlan(
            executor=self.kind,
            model=model,
            argv=("agy", *harness_args, *prompt_args),
            herdr_prompt_slot=(len(harness_args), len(harness_args) + 1) if prompt_text else None,
            herdr_kind="agy",
            herdr_args=(*harness_args, *prompt_args),
            env=build_worker_env(
                contract,
                attempt_id=attempt_id,
                base_env=base_env,
                db_path=db_path,
                state_path=state_path,
                scrub=restricted, **_restricted_planner_kwargs(restricted, base_env),
                offline_packages=restricted,
            ),
            cwd=cwd,
            prompt_path=str(prompt_path) if prompt_path is not None else None,
            prompt_text=prompt_text or None,
        )


class GeminiAdapter(HarnessAdapter):
    """Build stock Gemini CLI commands with optional sandbox mode."""

    kind: ExecutorKind = "gemini"

    def __init__(self, default_model: str = DEFAULT_GEMINI_MODEL) -> None:
        self._default_model = default_model

    @property
    def default_model(self) -> str:
        return self._default_model

    def _build_launch_plan(
        self,
        contract: TaskContract,
        *,
        prompt_text: str,
        prompt_path: Path | None = None,
        base_env: Mapping[str, str] | None = None,
        db_path: Path | None = None,
        state_path: Path | None = None,
        effort: str = "high",
        restricted: bool = False,
        attempt_id: int = 1,
        browser_mcp_server: str = "",
    ) -> LaunchPlan:
        prompt_text = attach_sandbox_browser_note(
            prompt_text, restricted=restricted, browser_mcp_server=browser_mcp_server,
        )
        model = self.default_model if contract.model is None else contract.model
        approval_args = (
            ("--sandbox", *worktree_git_dir_args(
                contract.worktree or contract.repo_root, "--include-directories",
            ), "--approval-mode", "auto_edit")
            if restricted else ("--approval-mode", "yolo")
        )
        harness_args = (*model_cli_args(model), *approval_args)
        prompt_args = (f"--prompt-interactive={prompt_text}",) if prompt_text else ()
        return LaunchPlan(
            executor=self.kind,
            model=model,
            argv=("gemini", *harness_args, *prompt_args),
            herdr_kind="gemini",
            herdr_args=(*harness_args, *prompt_args),
            herdr_prompt_slot=(len(harness_args), len(harness_args) + 1) if prompt_text else None,
            env=build_worker_env(
                contract, base_env=base_env, db_path=db_path, state_path=state_path,
                scrub=restricted, **_restricted_planner_kwargs(restricted, base_env), offline_packages=restricted,
                attempt_id=attempt_id,
            ),
            cwd=contract.worktree or contract.repo_root,
            prompt_path=str(prompt_path) if prompt_path is not None else None,
            prompt_text=prompt_text or None,
        )


class CustomHarnessAdapter(HarnessAdapter):
    """Build launch plans from a declarative HarnessSpec registered in config.json."""

    def __init__(self, spec: HarnessSpec, model_override: str | None = None) -> None:
        self._spec = spec
        self._default_model = model_override or spec.default_model

    @property
    def kind(self) -> ExecutorKind:
        return self._spec.name

    @property
    def default_model(self) -> str:
        return self._default_model

    @property
    def sends_model(self) -> bool:
        return template_sends_model(self._spec, restricted=False)

    def sends_model_for(self, *, restricted: bool = False) -> bool:
        # A --restricted launch selects restricted_argv_template, which may omit {model}.
        return template_sends_model(self._spec, restricted=restricted)

    def _build_launch_plan(
        self,
        contract: TaskContract,
        *,
        prompt_text: str,
        prompt_path: Path | None = None,
        base_env: Mapping[str, str] | None = None,
        db_path: Path | None = None,
        state_path: Path | None = None,
        effort: str = "high",
        restricted: bool = False,
        attempt_id: int = 1,
    ) -> LaunchPlan:
        model = self.default_model if contract.model is None else contract.model
        cwd = contract.worktree or contract.repo_root
        if restricted and not self._spec.restricted_argv_template:
            raise ValueError(
                f"Custom harness {self.kind!r} cannot run with --restricted unless "
                f"harnesses.{self.kind}.restricted_argv_template is configured"
            )
        chosen_template = self._spec.restricted_argv_template if restricted else self._spec.argv_template
        if chosen_template:
            selected: list[str] = []
            model_args = ()
            omit_model = not model_cli_args(model)
            for tok in chosen_template:
                if omit_model and "{model}" in tok:
                    if selected and selected[-1] in ("--model", "-m"):
                        selected.pop()
                    continue
                if tok == "{prompt}" and not prompt_text:
                    continue
                selected.append(tok.replace("{cwd}", "{worktree}"))
            expanded = render_argv_template(
                selected,
                executable=self._spec.executable,
                model=model,
                prompt=prompt_text,
                worktree=cwd,
                prompt_file=str(prompt_path) if prompt_path is not None else "",
                effort=effort,
                strict_placeholders=False,
            )
            argv = (self._spec.executable, *expanded)
            herdr_args = tuple(expanded)
        else:
            prompt_args = (prompt_text,) if prompt_text else ()
            model_args = model_cli_args(model)
            herdr_args = (*model_args, *prompt_args)
            argv = (self._spec.executable, *herdr_args)
        return LaunchPlan(
            executor=self.kind,
            model=model,
            argv=argv,
            herdr_prompt_slot=(
                (len(model_args), len(model_args) + 1) if prompt_text and not chosen_template else None
            ),
            herdr_kind=self._spec.herdr_kind,
            herdr_args=herdr_args,
            env=build_worker_env(
                contract,
                attempt_id=attempt_id,
                base_env=base_env,
                db_path=db_path,
                state_path=state_path,
                scrub=restricted, **_restricted_planner_kwargs(restricted, base_env),
                offline_packages=restricted,
            ),
            cwd=cwd,
            prompt_path=str(prompt_path) if prompt_path is not None else None,
            prompt_text=prompt_text or None,
        )


def _prompt_separator(rest: list[str], value_opts: frozenset[str]) -> list[str]:
    """Insert `--` before a final prompt that starts with a dash so it is not read as a flag."""
    if (
        rest and rest[-1] != "-" and rest[-1].startswith("-") and "--" not in rest
        and (len(rest) < 2 or rest[-2] not in value_opts)
    ):
        rest.insert(len(rest) - 1, "--")
    return rest


_CLAUDE_VALUE_OPTS = frozenset({
    "--model", "--effort", "--permission-mode", "--permission-prompts", "--allowedTools", "--add-dir",
})
_CODEX_VALUE_OPTS = frozenset({
    "-m", "--model", "-s", "--sandbox", "-C", "--cd", "-c", "--config", "-p", "--profile",
    "--add-dir",
})


def _codex_sandbox_mode(tokens: Sequence[str]) -> str | None:
    """The Codex sandbox mode named in `tokens` (None when absent; "bypass" for the bypass flag)."""
    mode: str | None = None
    for index, token in enumerate(tokens):
        if token == "--dangerously-bypass-approvals-and-sandbox":
            return "bypass"
        if token in ("-s", "--sandbox") and index + 1 < len(tokens):
            mode = tokens[index + 1]
        elif token.startswith("--sandbox="):
            mode = token.split("=", 1)[1]
    return mode


def _codex_add_dir_values(tokens: Sequence[str]) -> set[str]:
    values: set[str] = set()
    for index, token in enumerate(tokens):
        if token == "--add-dir" and index + 1 < len(tokens):
            values.add(tokens[index + 1])
        elif token.startswith("--add-dir="):
            values.add(token.split("=", 1)[1])
    return values


_CODEX_NEVER_APPROVE = 'approval_policy="never"'


def _codex_has_approval_policy(tokens: Sequence[str]) -> bool:
    for index, token in enumerate(tokens):
        if token in ("-c", "--config") and index + 1 < len(tokens):
            if tokens[index + 1].replace(" ", "").startswith("approval_policy="):
                return True
        elif token.startswith(("--config=approval_policy=", "-c=approval_policy=")):
            return True
    return False


def codex_unattended_policy_args(
    tokens: Sequence[str], cwd: str | Path | None, *, add_git_dirs: bool = True,
) -> tuple[list[str], list[str]]:
    """Return (tokens without conflicting flags, flags to add) for an unattended `codex exec`.

    The sandbox is always explicit. codex-cli refuses `--sandbox` together with
    `--approve-for-me` (exit 2), so `--approve-for-me` is always stripped:
    - bypass flag present: nothing is added.
    - explicit `-s/--sandbox`: kept as the caller set it.
    - no explicit sandbox: `--sandbox workspace-write` is added.
    `-c approval_policy="never"` is added unless an approval policy is set, and derived
    worktree Git `--add-dir` paths are added for workspace-write.
    """
    rest = list(tokens)
    if "--dangerously-bypass-approvals-and-sandbox" in rest:
        return rest, []
    rest = [token for token in rest if token != "--approve-for-me"]
    mode = _codex_sandbox_mode(rest)
    added: list[str] = []
    if mode is None:
        added.extend(("--sandbox", "workspace-write"))
        mode = "workspace-write"
    if not _codex_has_approval_policy(rest):
        added.extend(("-c", _CODEX_NEVER_APPROVE))
    if add_git_dirs and mode == "workspace-write":
        added.extend(missing_codex_git_add_dirs(rest, cwd))
    return rest, added


def missing_codex_git_add_dirs(tokens: Sequence[str], cwd: str | Path | None) -> list[str]:
    """`--add-dir <path>` pairs for derived worktree Git paths not yet present in `tokens`."""
    if not cwd:
        return []
    present = _codex_add_dir_values(tokens)
    missing: list[str] = []
    for path in resolve_worktree_git_write_paths(cwd, include_packed_refs_locks=True):
        if path not in present:
            missing.extend(("--add-dir", path))
            present.add(path)
    return missing


def build_headless_argv(plan: LaunchPlan) -> tuple[str, ...]:
    """Return the non-interactive argv for a plan (used by the subprocess backend only).

    Claude gets `-p --permission-mode bypassPermissions`; Codex gets `exec` with an explicit sandbox (the plan's, else `--sandbox workspace-write`) and
    `approval_policy="never"`; never `--approve-for-me`, which codex-cli refuses beside `--sandbox`.
    Any other command (agy, gemini, custom, synthetic) is returned unchanged. The call is
    idempotent and never mutates `plan.argv`, which interactive backends keep using.
    """
    argv = tuple(plan.argv)
    if not argv:
        return argv
    exe = os.path.basename(argv[0])
    rest = list(argv[1:])
    if exe == "claude":
        prefix: list[str] = [argv[0]]
        options_end = rest.index("--") if "--" in rest else len(rest)
        if rest and rest[-1] == plan.prompt_text and options_end == len(rest):
            options_end -= 1
        if "-p" not in rest[:options_end] and "--print" not in rest[:options_end]:
            prefix.append("-p")
        for index, token in enumerate(rest[:options_end]):
            if token == "--permission-mode" and index + 1 < options_end:
                if rest[index + 1] in ("auto", "acceptEdits"):
                    rest[index + 1] = "bypassPermissions"
            elif token in ("--permission-mode=auto", "--permission-mode=acceptEdits"):
                rest[index] = "--permission-mode=bypassPermissions"
        if "--permission-mode" not in rest[:options_end] and not any(
            t.startswith("--permission-mode=") for t in rest[:options_end]
        ):
            prefix.extend(["--permission-mode", "bypassPermissions"])
        return (*prefix, *_prompt_separator(rest, _CLAUDE_VALUE_OPTS))
    if exe == "codex":
        if rest[:1] == ["exec"]:
            rest = rest[1:]
        # codex-cli rejects --full-auto (exit 2); drop a stray one and never add it.
        rest = [tok for tok in rest if tok != "--full-auto"]
        # A workspace-write sandbox in a linked worktree also needs its Git dirs writable.
        rest, added = codex_unattended_policy_args(rest, plan.cwd)
        return (argv[0], "exec", *added, *_prompt_separator(rest, _CODEX_VALUE_OPTS))
    return argv


def get_adapter(executor: str, *, custom_harnesses: Mapping[str, Any] | None = None) -> HarnessAdapter:
    """Return the adapter for any built-in or user-registered harness name or alias."""
    spec, alias_model = resolve_harness_spec(executor, custom=custom_harnesses)
    if spec.name == "claude":
        return ClaudeAdapter(alias_model or spec.default_model)
    if spec.name == "codex":
        return CodexAdapter()
    if spec.name == "agy":
        return AgyAdapter(alias_model or spec.default_model)
    if spec.name == "gemini":
        return GeminiAdapter(alias_model or spec.default_model)
    return CustomHarnessAdapter(spec, model_override=alias_model)


def _trust_path_keys(path: Path | str, *, ancestors: bool = False) -> list[str]:
    raw = Path(path)
    resolved = raw.resolve()
    paths = [resolved]
    if ancestors:
        paths.extend(resolved.parents)
    paths.append(raw)
    if ancestors:
        paths.extend(raw.parents)
    return list(dict.fromkeys(str(item) for item in paths))


def _nearest_trust_entry(
    projects: Mapping[str, object], repo_root: Path | str, field: str,
) -> dict[str, object] | None:
    """The first explicit decision wins, including distrust or an unknown value."""
    for key in _trust_path_keys(repo_root, ancestors=True):
        entry = projects.get(key)
        if isinstance(entry, dict) and field in entry:
            return entry
    return None


def _atomic_trust_write(path: Path, content: str) -> bool:
    """Replace an existing config only after the full new content is ready."""
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return True


def ensure_claude_worktree_trusted(
    repo_root: Path | str,
    worktree_path: Path | str,
    *,
    claude_json_path: Path | None = None,
) -> bool:
    """Inherit Claude trust and MCP approvals from an already trusted repo or ancestor."""
    cfg_path = (Path.home() / ".claude.json") if claude_json_path is None else Path(claude_json_path)
    if not cfg_path.is_file():
        return False
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    projects = data.get("projects")
    if not isinstance(projects, dict):
        return False

    parent_entry = None
    for key in _trust_path_keys(repo_root, ancestors=True):
        entry = projects.get(key)
        if isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True:
            parent_entry = entry
            break
    if parent_entry is None:
        return False

    wt_keys = _trust_path_keys(worktree_path)
    enabled_servers = parent_entry.get("enabledMcpjsonServers")
    enabled_servers = list(enabled_servers) if isinstance(enabled_servers, list) else []
    changed = False
    for wt_key in wt_keys:
        existing = projects.get(wt_key)
        if isinstance(existing, dict) and existing.get("hasTrustDialogAccepted") is True:
            if not existing.get("enabledMcpjsonServers") and enabled_servers:
                existing["enabledMcpjsonServers"] = list(enabled_servers)
                changed = True
            continue
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.setdefault("allowedTools", [])
        merged.setdefault("disabledMcpjsonServers", [])
        if not merged.get("enabledMcpjsonServers"):
            merged["enabledMcpjsonServers"] = list(enabled_servers)
        merged.setdefault("mcpContextUris", [])
        merged.setdefault("mcpServers", {})
        merged["hasTrustDialogAccepted"] = True
        merged["hasClaudeMdExternalIncludesApproved"] = bool(
            parent_entry.get("hasClaudeMdExternalIncludesApproved", False)
        )
        merged["hasClaudeMdExternalIncludesWarningShown"] = bool(
            parent_entry.get("hasClaudeMdExternalIncludesWarningShown", False)
        )
        projects[wt_key] = merged
        changed = True

    if not changed:
        return False

    return _atomic_trust_write(cfg_path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


_WORKTREE_TRUST_MARKER = "# managed-by:pitloop-worktree-trust"


def ensure_codex_worktree_trusted(
    repo_root: Path | str,
    worktree_path: Path | str,
    *,
    codex_config_path: Path | None = None,
) -> bool:
    """Append managed Codex trust only when an ancestor is trusted and no entry exists."""
    path = codex_config_toml_path() if codex_config_path is None else Path(codex_config_path)
    try:
        with path.open(encoding="utf-8", newline="") as handle:
            text = handle.read()
        data = tomllib.loads(text)
        projects = data.get("projects", {})
        if not isinstance(projects, dict):
            return False
        if any(key in projects for key in _trust_path_keys(worktree_path)):
            return False
        parent_entry = _nearest_trust_entry(projects, repo_root, "trust_level")
        if parent_entry is None or parent_entry["trust_level"] != "trusted":
            return False
        quoted_path = json.dumps(str(Path(worktree_path).resolve()), ensure_ascii=False)
        updated = (
            text + ("\n" if text and not text.endswith("\n") else "")
            + f'\n{_WORKTREE_TRUST_MARKER}\n[projects.{quoted_path}]\ntrust_level = "trusted"\n'
        )
        tomllib.loads(updated)
        return _atomic_trust_write(path, updated)
    except (OSError, ValueError):
        return False


def ensure_worktree_trusted(
    repo_root: Path | str,
    worktree_path: Path | str,
    *,
    claude_json_path: Path | None = None,
    codex_config_path: Path | None = None,
) -> dict[str, bool]:
    """Apply both trust stores independently; unreadable configs never block dispatch."""
    results = {"claude": False, "codex": False}
    for name, action, kwargs in (
        ("claude", ensure_claude_worktree_trusted, {"claude_json_path": claude_json_path}),
        ("codex", ensure_codex_worktree_trusted, {"codex_config_path": codex_config_path}),
    ):
        try:
            results[name] = action(repo_root, worktree_path, **kwargs)
        except (OSError, ValueError):
            pass
    return results


def _prune_codex_worktree_trust(path: Path, keys: list[str]) -> bool:
    with path.open(encoding="utf-8", newline="") as handle:
        text = handle.read()
    data = tomllib.loads(text)
    if not isinstance(data.get("projects"), dict):
        return False
    # Only our exact generated blocks are candidates. Compare parsed configs too:
    # user additions to a managed table, or marker text inside a string, must survive.
    pattern = re.compile(
        rf'^{re.escape(_WORKTREE_TRUST_MARKER)}\n'
        r'(\[projects\.[^\n]+\]\ntrust_level = "trusted"\n)', re.MULTILINE,
    )
    changed = False
    for match in reversed(list(pattern.finditer(text))):
        block = tomllib.loads(match[1])
        entries = block.get("projects", {})
        if len(entries) != 1:
            continue
        key = next(iter(entries))
        if key not in keys or data.get("projects", {}).get(key) != entries[key]:
            continue
        updated = text[:match.start()] + text[match.end():]
        expected = {**data, "projects": dict(data["projects"])}
        del expected["projects"][key]
        parsed = tomllib.loads(updated)
        if not expected["projects"] and "projects" not in parsed:
            del expected["projects"]
        if parsed != expected:
            continue
        text, data, changed = updated, expected, True
    return _atomic_trust_write(path, text) if changed else False


def prune_worktree_trust(
    worktree_path: Path | str,
    *,
    claude_json_path: Path | None = None,
    codex_config_path: Path | None = None,
) -> dict[str, bool]:
    """Prune Claude entries and unchanged Pitloop-owned Codex blocks after removal."""
    results = {"claude": False, "codex": False}
    try:
        keys = _trust_path_keys(worktree_path)
    except OSError:
        return results
    path = Path.home() / ".claude.json" if claude_json_path is None else Path(claude_json_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        projects = data.get("projects") if isinstance(data, dict) else None
        if isinstance(projects, dict) and any(key in projects for key in keys):
            for key in keys:
                projects.pop(key, None)
            results["claude"] = _atomic_trust_write(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    except (OSError, ValueError):
        pass
    path = codex_config_toml_path() if codex_config_path is None else Path(codex_config_path)
    try:
        results["codex"] = _prune_codex_worktree_trust(path, keys)
    except (OSError, ValueError):
        pass
    return results
