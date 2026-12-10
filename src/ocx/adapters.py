"""Build symmetric launch plans for replaceable coding harnesses."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
import os
from pathlib import Path
import re
import tomllib

from .schema import ExecutorKind, LaunchPlan, TaskContract
from .workspace_profiles import worker_profile_env

from .harness_manifests import render_argv_template
from .harnesses import HarnessSpec, resolve_harness_spec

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


def codex_mcp_disable_args(allowlist: Sequence[str], *, codex_config_path: Path | None = None) -> list[str]:
    """Return `-c mcp_servers.<name>.enabled=false` pairs for Codex MCP servers not in `allowlist`.

    An empty allowlist returns nothing, so existing launches are unchanged. A missing, unreadable,
    or invalid Codex config also returns nothing (fail open). Names outside `[A-Za-z0-9_-]+`
    are skipped because they cannot form a safe dotted `-c` key.
    """
    allowed = {name.strip() for name in allowlist if isinstance(name, str) and name.strip()}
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


def _inherited_planner(source: Mapping[str, str]) -> tuple[str, str]:
    """Return (pane, session): an inherited planner address wins over the local pane."""
    existing = (source.get("OCX_PLANNER_PANE") or "").strip()
    if existing:
        return existing, (source.get("OCX_PLANNER_SESSION") or "").strip()
    return (source.get("HERDR_PANE_ID") or "").strip(), (source.get("HERDR_SESSION") or "").strip()


def _restricted_planner_kwargs(restricted: bool, base_env: Mapping[str, str] | None) -> dict[str, str]:
    """Return the planner address for scrubbed (restricted) launches so they can still report back."""
    if not restricted:
        return {}
    pane, session = _inherited_planner(os.environ if base_env is None else base_env)
    if not pane:
        return {}
    return {"planner_pane_id": pane, "planner_session": session}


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
) -> dict[str, str]:
    """Copy the chosen environment and replace inherited OCX task markers.

    The launching pane becomes the executor's return address (OCX_PLANNER_PANE) so a
    finished turn can notify the planner that owns the task.
    """
    source = os.environ if base_env is None else base_env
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
            if not name.startswith("OCX_")
        }
    worker_env.update({
        "OCX_ROLE": "executor",
        "OCX_PROJECT": contract.project,
        "OCX_TASK_ID": contract.task_id,
        "OCX_TIER": str(contract.tier),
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

    @abstractmethod
    def build_launch_plan(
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
    ) -> LaunchPlan:
        """Return the command, environment, and working directory."""
        raise NotImplementedError


class ClaudeAdapter(HarnessAdapter):
    """Build Claude Code commands (full parity by default; optional symmetric restriction)."""

    kind: ExecutorKind = "claude"

    def __init__(self, default_model: str = DEFAULT_CLAUDE_MODEL) -> None:
        self._default_model = default_model

    @property
    def default_model(self) -> str:
        return self._default_model

    def build_launch_plan(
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
    ) -> LaunchPlan:
        model = self.default_model if contract.model is None else contract.model
        cwd = contract.worktree or contract.repo_root
        harness_args = (*model_cli_args(model), "--effort", effort)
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

    def build_launch_plan(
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
    ) -> LaunchPlan:
        model = self.default_model if contract.model is None else contract.model
        cwd = contract.worktree or contract.repo_root
        sandbox_args = ("--sandbox", "workspace-write") if restricted else ()
        notify_args = ("-c", 'notify=["ocx2", "codex-notify"]')
        mcp_args = tuple(codex_mcp_disable_args(mcp_allowlist, codex_config_path=codex_config_path))
        harness_args = (*model_cli_args(model), *notify_args, *mcp_args, *sandbox_args)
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

    def build_launch_plan(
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
    ) -> LaunchPlan:
        model = self.default_model if contract.model is None else contract.model
        cwd = contract.worktree or contract.repo_root
        sandbox_args = ("--sandbox", "--mode", "accept-edits") if restricted else ("--mode", "auto")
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

    def build_launch_plan(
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
    ) -> LaunchPlan:
        model = self.default_model if contract.model is None else contract.model
        approval_args = ("--sandbox", "--approval-mode", "auto_edit") if restricted else ("--approval-mode", "yolo")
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

    def build_launch_plan(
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
    "--model", "--effort", "--permission-mode", "--permission-prompts", "--allowedTools",
})
_CODEX_VALUE_OPTS = frozenset({
    "-m", "--model", "-s", "--sandbox", "-C", "--cd", "-c", "--config", "-p", "--profile",
})


def build_headless_argv(plan: LaunchPlan) -> tuple[str, ...]:
    """Return the non-interactive argv for a plan (used by the subprocess backend only).

    Claude gets `-p --permission-mode bypassPermissions`; Codex gets `exec --sandbox workspace-write --approve-for-me`.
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
        if "-p" not in rest and "--print" not in rest:
            prefix.append("-p")
        if "--permission-mode" not in rest and not any(t.startswith("--permission-mode=") for t in rest):
            prefix.extend(["--permission-mode", "bypassPermissions"])
        if len(prefix) == 1:
            return argv
        return (*prefix, *_prompt_separator(rest, _CLAUDE_VALUE_OPTS))
    if exe == "codex":
        if rest[:1] == ["exec"]:
            rest = rest[1:]
        # codex-cli rejects --full-auto (exit 2); drop a stray one and never add it.
        rest = [tok for tok in rest if tok != "--full-auto"]
        bypass = "--dangerously-bypass-approvals-and-sandbox" in rest
        has_sandbox = bypass or any(
            tok in ("-s", "--sandbox") or tok.startswith("--sandbox=") for tok in rest
        )
        has_approve = bypass or "--approve-for-me" in rest
        prefix = [argv[0], "exec"]
        if not has_sandbox:
            prefix.extend(["--sandbox", "workspace-write"])
        if not has_approve:
            prefix.append("--approve-for-me")
        return (*prefix, *_prompt_separator(rest, _CODEX_VALUE_OPTS))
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


def ensure_claude_worktree_trusted(
    repo_root: Path | str,
    worktree_path: Path | str,
    *,
    claude_json_path: Path | None = None,
) -> bool:
    """Inherit Claude Code folder trust for a child worktree ONLY if parent repo_root is already trusted."""
    import json
    import tempfile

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

    repo_candidates = [str(Path(repo_root)), str(Path(repo_root).resolve())]
    parent_entry = None
    for candidate in repo_candidates:
        item = projects.get(candidate)
        if isinstance(item, dict) and item.get("hasTrustDialogAccepted") is True:
            parent_entry = item
            break
    if parent_entry is None:
        return False

    wt_keys = list(dict.fromkeys([str(Path(worktree_path)), str(Path(worktree_path).resolve())]))
    changed = False
    for wt_key in wt_keys:
        existing = projects.get(wt_key)
        if isinstance(existing, dict) and existing.get("hasTrustDialogAccepted") is True:
            continue
        merged = dict(existing) if isinstance(existing, dict) else {}
        merged.setdefault("allowedTools", [])
        merged.setdefault("disabledMcpjsonServers", [])
        merged.setdefault("enabledMcpjsonServers", [])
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

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=cfg_path.parent,
            prefix=".claude.json.", suffix=".tmp", delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, cfg_path)
    except OSError:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        return False
    return True
