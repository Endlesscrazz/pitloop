"""Profile-driven PreToolUse decisions; inspected commands are never executed."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import json
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any, Literal

from .schema import GuardrailsSpec, RoleBoundariesSpec


@dataclass(frozen=True)
class GuardrailDecision:
    action: Literal["allow", "deny", "ask"]
    rule: str
    reason: str


_ALLOW = GuardrailDecision("allow", "", "")
_SHELL = {"Bash", "shell", "exec_command", "run_command"}
_WRITE = {"Write", "Edit", "MultiEdit", "write_file", "edit_file", "write_to_file",
          "replace_file_content", "multi_replace_file_content", "apply_patch"}
_MESSAGE = {"SendMessage", "send_message"}
_SECRET_VAR = re.compile(r"(^|_)(KEY|TOKEN|SECRET|PASSWORD)(_|$)", re.I)


def _normalize(payload: Mapping[str, Any]) -> tuple[str, Any]:
    call = payload.get("toolCall")
    if isinstance(call, Mapping):
        name, args = call.get("name", ""), call.get("args", {})
    else:
        name, args = payload.get("tool_name", ""), payload.get("tool_input", {})
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except ValueError:
            pass  # apply_patch accepts raw patch text.
    return str(name).rsplit(".", 1)[-1], args


def _paths(name: str, args: Any) -> list[str]:
    if name == "apply_patch":
        patch = args
        if isinstance(args, Mapping):
            patch = args.get("patch", args.get("input", ""))
        if not isinstance(patch, str):
            return []
        return [a or b for a, b in re.findall(
            r"^\*\*\* (?:Update|Add|Delete) File: (.+)$|^\*\*\* Move to: (.+)$", patch, re.M)]
    if not isinstance(args, Mapping):
        return []
    result = [args[k] for k in ("file_path", "path", "Path", "target_file", "TargetFile")
              if isinstance(args.get(k), str)]
    for key in ("edits", "files", "replacements"):
        if isinstance(args.get(key), list):
            for item in args[key]:
                result.extend(_paths("Edit", item))
    return result


def _tokens(command: str) -> list[str]:
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = "#"
        return list(lexer)
    except ValueError:
        return command.split()


def _segments(tokens: list[str]) -> list[list[str]]:
    parts: list[list[str]] = [[]]
    for token in tokens:
        if token in (";", "&&", "||", "|", "&", "(", ")") or token.isspace():
            parts.append([])
        else:
            parts[-1].append(token)
    result = []
    for part in parts:
        if not part:
            continue
        if Path(part[0]).name in {"sh", "bash", "zsh", "dash"}:
            command_index = next((i + 1 for i, t in enumerate(part)
                                  if t.startswith("-") and "c" in t), None)
            if command_index is not None and command_index < len(part):
                result.extend(_segments(_tokens(part[command_index])))
                continue
        result.append(part)
    return result


def _git_output(cwd: Path, *args: str) -> str:
    try:
        result = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True,
                                text=True, timeout=1, check=False)
        return result.stdout.strip() if result.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _env_path(value: str) -> bool:
    name = Path(value).name
    return name == ".env" or (name.startswith(".env.") and not
                              name.endswith((".example", ".template")))


def _safe_sink(tokens: list[str], cwd: Path) -> bool:
    # Only git-confirmed ignored files qualify as safe destinations.
    if any(t in tokens for t in (">&", "&>", "&>>")):
        return False
    destination = None
    for index, token in enumerate(tokens[:-1]):
        if token in (">", ">>"):
            if index and tokens[index - 1] in ("1", "2"):
                # Descriptor redirects need full shell analysis; fail closed.
                return False
            target = tokens[index + 1]
            if target.startswith(("&", "/dev/")) or "$" in target:
                return False
            path = Path(target).expanduser()
            if not path.is_absolute():
                path = cwd / path
            destination = path.resolve()
    return destination is not None and bool(_git_output(cwd, "check-ignore", "--", str(destination)))


def _secret_command(command: str, cwd: Path) -> bool:
    for part in _segments(_tokens(command)):
        if part and Path(part[0]).stem == "sync_secret":
            continue
        readers = {"cat", "head", "tail", "less", "more", "grep", "rg", "print", "sed", "awk"}
        if any(Path(t).name in readers for t in part) and any(_env_path(t) for t in part):
            return True
        joined = " ".join(part)
        if re.search(r"\baz\s+keyvault\s+secret\s+show\b", joined):
            name_only = any((t == "--query" and i + 1 < len(part) and part[i + 1] == "name")
                            or t == "--query=name" for i, t in enumerate(part))
            if not name_only and not _safe_sink(part, cwd):
                return True
        if (re.search(r"\bop\s+(?:read|item\s+get)\b", joined)
                or re.search(r"\bgcloud\s+secrets\s+versions\s+access\b", joined)):
            if not _safe_sink(part, cwd):
                return True
        if part and Path(part[0]).name in ("env", "printenv"):
            args = []
            skip = False
            for token in part[1:]:
                if skip:
                    skip = False
                    continue
                if token in ("-u", "--unset", "-C", "--chdir"):
                    skip = True
                elif not token.startswith("-"):
                    args.append(token)
            if Path(part[0]).name == "env":
                # env runs a command after its options and variable assignments.
                args = [t for t in args if not re.match(r"^[A-Za-z_][A-Za-z_0-9]*=", t)]
                args = args[:1]
            if not args or any(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", t)
                               and _SECRET_VAR.search(t) for t in args):
                return True
        if re.search(r"\b(?:echo|printf|print)\b", joined):
            if any(_SECRET_VAR.search(v) for v in re.findall(r"\$\{?([A-Za-z_][A-Za-z_0-9]*)", joined)):
                return True
    return False


def _git_decision(command: str, cwd: Path, spec: GuardrailsSpec) -> GuardrailDecision:
    for part in _segments(_tokens(command)):
        try:
            index = next(i for i, t in enumerate(part) if Path(t).name == "git") + 1
        except StopIteration:
            continue
        repo = cwd
        while index < len(part) and part[index].startswith("-"):
            option = part[index]
            if option in ("-C", "-c", "--git-dir", "--work-tree") and index + 1 < len(part):
                if option in ("-C", "--work-tree"):
                    repo = (repo / part[index + 1]).resolve()
                index += 2
            else:
                if option.startswith("-C") and len(option) > 2:
                    repo = (repo / option[2:]).resolve()
                index += 1
        if index >= len(part):
            continue
        subcommand, args = part[index], part[index + 1:]
        if ((subcommand == "reset" and "--hard" in args)
                or (subcommand == "clean" and any(t.startswith("-") and "f" in t for t in args)
                    and any(t.startswith("-") and "d" in t for t in args))
                or (subcommand == "checkout" and "--" in args and "." in args)
                or (subcommand == "branch" and "-D" in args)):
            return GuardrailDecision("ask", "git_destructive", "This git command discards local work.")
        if subcommand != "push":
            continue
        positional = []
        skip = False
        remote_option = False
        for token in args:
            if skip:
                skip = False
                continue
            if token in ("--repo", "-o", "--push-option", "--receive-pack", "--exec"):
                skip = True
                remote_option |= token == "--repo"
            elif token.startswith("--repo="):
                remote_option = True
            elif token in (">", ">>"):
                break
            elif not token.startswith("-"):
                positional.append(token)
        refs = positional if remote_option else positional[1:]
        destinations = [ref.lstrip("+").split(":")[-1] for ref in refs]
        protected = any(dest.removeprefix("refs/heads/") in spec.protected_branches for dest in destinations)
        force = any(t in ("--force", "--force-with-lease", "--force-if-includes") or t.startswith("--force-with-lease=")
                    or re.fullmatch(r"-[a-zA-Z]*f[a-zA-Z]*", t) or t.startswith("+") for t in args)
        unknown_target = (not refs or any(t in args for t in ("--all", "--mirror", "--delete", "--tags"))
                          or any("*" in dest or dest in ("HEAD", "") for dest in destinations))
        if force and (protected or unknown_target):
            return GuardrailDecision("deny", "git_force_push", "Force push has a protected or unspecified destination.")
        needs_branch = not refs or any(dest in ("HEAD", "") for dest in destinations)
        if not protected and needs_branch and not any(t in args for t in ("--all", "--mirror", "--tags")):
            protected = _git_output(repo, "symbolic-ref", "--quiet", "--short", "HEAD") in spec.protected_branches
        if "--all" in args or "--mirror" in args or any("*" in r for r in refs):
            protected = True
        if protected:
            repo_name = repo.resolve().name
            if spec.allow_push_main_repos:
                toplevel = _git_output(repo, "rev-parse", "--show-toplevel")
                if toplevel:
                    repo_name = Path(toplevel).name
            if repo_name not in spec.allow_push_main_repos:
                return GuardrailDecision("deny", "git_push_protected", "Direct pushes to protected branches are blocked.")
    return _ALLOW


def _resolve(value: str, base: Path) -> Path:
    return (base / Path(value).expanduser()).resolve()


def _role_decision(paths: list[str], cwd: Path, spec: RoleBoundariesSpec) -> GuardrailDecision:
    if not spec.workspace_root:
        return _ALLOW
    root = Path(spec.workspace_root).expanduser().resolve()
    if not cwd.is_relative_to(root):
        return _ALLOW
    projects = _resolve(spec.projects_dir, root) if spec.projects_dir else None

    def owner(path: Path) -> str | None:
        if projects is None or not path.is_relative_to(projects):
            return None
        parts = path.relative_to(projects).parts
        return parts[0].removesuffix("-worktrees") if parts else None

    project = owner(cwd)
    master = not project and any(cwd.is_relative_to(_resolve(d, root)) for d in spec.master_dirs)
    for raw in paths:
        path = _resolve(raw, cwd)
        forbidden = master and owner(path) is not None
        if project:
            forbidden = (owner(path) not in (None, project)
                         or any(path == _resolve(f, root) or path.is_relative_to(_resolve(f, root))
                                for f in spec.master_only_files))
        if forbidden:
            return GuardrailDecision("deny", "role_boundary", "The target belongs to another workspace role or project.")
    return _ALLOW


def evaluate_guardrails(payload: Mapping[str, Any], *, harness: str, cwd: str,
                        spec: GuardrailsSpec) -> GuardrailDecision:
    """Evaluate enabled rules in secrets, git, role, escalation order."""
    name, args = _normalize(payload)
    base = Path(cwd).expanduser().resolve()
    data = args if isinstance(args, Mapping) else {}
    command = next((data[k] for k in ("command", "cmd", "CommandLine", "commandLine") if k in data), "") if name in _SHELL else ""
    if isinstance(command, list):
        command = shlex.join(str(item) for item in command)
    paths = _paths(name, args) if name in _WRITE or name in {"Read", "read_file"} else []
    if spec.secrets_enabled:
        if command and _secret_command(str(command), base):
            return GuardrailDecision("deny", "secrets", "This command may expose secret values in the transcript.")
        if name in {"Read", "read_file"} and any(_env_path(p) for p in paths):
            return GuardrailDecision("deny", "secrets", "Reading this file exposes secret values in the transcript.")
    if spec.git_enabled and command:
        decision = _git_decision(str(command), base, spec)
        if decision.action != "allow":
            return decision
    if spec.role_boundaries.enabled and name in _WRITE:
        decision = _role_decision(paths, base, spec.role_boundaries)
        if decision.action != "allow":
            return decision
    gate = spec.escalation_gate
    if gate.enabled and name in _MESSAGE:
        recipient = str(next((data[key] for key in ("to", "recipient", "Recipient", "target", "recipient_name")
                              if key in data), ""))
        body = str(next((data[key] for key in ("message", "Message", "content", "body") if key in data), ""))
        if any(tag.casefold() in body.casefold() for tag in gate.exempt_tags):
            return _ALLOW
        if gate.target_pattern and re.search(gate.target_pattern, recipient):
            if gate.required_tags and not any(tag.casefold() in body.casefold() for tag in gate.required_tags):
                return GuardrailDecision("deny", "escalation_gate", "The message needs a required escalation tag.")
            if len(body.split()) > gate.max_words:
                return GuardrailDecision("deny", "escalation_gate", "The message exceeds the escalation word limit.")
        if any(re.search(pattern, body) for pattern in gate.block_patterns):
            return GuardrailDecision("deny", "escalation_gate", "The message matches a blocked escalation pattern.")
    return _ALLOW


def format_guardrail_response(decision: GuardrailDecision, harness: str) -> dict[str, Any]:
    if decision.action == "allow":
        return {}
    reason = f"[pitloop:{decision.rule}] {decision.reason}"
    if harness == "claude":
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision.action,
                                       "permissionDecisionReason": reason}}
    if harness == "agy":
        return {"decision": decision.action, "reason": reason}
    if harness == "codex":
        return {"decision": "block", "reason": reason}
    raise ValueError(f"Unsupported guardrail harness: {harness}")
