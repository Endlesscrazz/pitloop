"""Profile-driven PreToolUse decisions; inspected commands are never executed."""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
import functools
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
from typing import Any, Literal

from . import config
from .schema import DEFAULT_POOL_PANE_REASON, GuardrailRulesSpec, GuardrailsSpec, RoleBoundariesSpec, SubagentTierSpec
from .harness_contract import HARNESS_CONTRACTS, normalize_tool_call, unified_pre_tool_matcher


@dataclass(frozen=True)
class GuardrailDecision:
    action: Literal["allow", "deny", "ask"]
    rule: str
    reason: str


_ALLOW = GuardrailDecision("allow", "", "")


def _tool_names(kind: str) -> set[str]:
    return {name for contract in HARNESS_CONTRACTS.values()
            for name in getattr(contract, kind + "_tools")}


_SHELL = _tool_names("shell")
_WRITE = _tool_names("write")
_MESSAGE = _tool_names("message")
_SUBAGENT = _tool_names("subagent")
_SECRET_VAR = re.compile(r"(^|_)(KEY|TOKEN|SECRET|PASSWORD)(_|$)|(API|SECRET|PRIVATE|ACCESS)KEY$"
                         r"|(AUTH|GH|ACCESS|API)TOKEN$", re.I)
_SHELLS = {"sh", "bash", "zsh", "dash"}
_WRAPPERS = {"command", "exec", "time", "sudo", "nohup", "builtin"}
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z_0-9]*=")
_PUNCT = re.compile(r"&&|\|\||>\||>>|&>>|&>|>&|[;&|<>()\n]")
_READERS = {"cat", "head", "tail", "less", "more", "grep", "egrep", "fgrep", "rg", "print", "sed", "awk",
            "source", "bat", "nl", "tac", "cut", "sort", "strings", "xxd", "od"}
_PG_CLIENTS = {"psql", "pg_dump", "pg_restore", "pg_dumpall", "pgcli"}
_ECHO = {"echo", "printf", "print"}
_PRINTERS = _ECHO | {"cat", "tee"}
_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "{", "!"}
_DECLARERS = {"export", "local", "readonly", "declare", "typeset"}
_FIND_EXEC = {"-exec", "-execdir", "-ok", "-okdir"}
_XARGS_VALUE = "ILnPEsdRJSa"  # Short flags that take a value, attached (-n1) or as the next token (-n 1).
_XARGS_BOOL = "0rtpxoeil"  # -e, -i and -l take only an attached value.
_XARGS_LONG_VALUE = {"--max-args", "--max-procs", "--max-chars", "--delimiter", "--arg-file", "--process-slot-var"}
_XARGS_LONG_BOOL = {"--null", "--no-run-if-empty", "--verbose", "--interactive", "--exit", "--open-tty",
                    "--replace", "--max-lines", "--eof", "--show-limits"}
_FD = "\x01"  # Marks a digit written directly against a redirect, so 1> never reads like the argument in "-n 1 >".
# Commands that run another command given as later arguments.
_RUNNERS = {"timeout", "gtimeout", "nice", "ionice", "stdbuf", "setsid", "caffeinate", "chroot", "doas", "unbuffer",
            "docker", "podman", "kubectl", "uv", "npx", "pnpm", "yarn", "poetry", "pipenv", "doppler", "direnv", "mise",
            "arch", "strace", "ltrace", "chronic", "runuser", "systemd-run",
            "function", "coproc", "repeat", "noglob", "nocorrect"}
# Commands that also run one quoted argument as shell text.
_SCRIPT_RUNNERS = {"ssh", "sshpass", "tmux", "sg", "watch", "su", "trap", "parallel", "flock", "script", "ksh", "fish"}
# Per CLI: (boolean flags, flags that take a value). Any other flag makes the subcommand ambiguous.
_CLI_FLAGS = {
    "az": ({"--debug", "--verbose", "--only-show-errors", "--help", "-h"},
           {"--subscription", "--output", "-o", "--query", "--vault-name", "--name", "-n", "--id",
            "--resource-group", "-g"}),
    "gcloud": ({"--quiet", "-q", "--help", "-h", "--log-http", "--user-output-enabled", "--no-user-output-enabled"},
               {"--project", "--account", "--configuration", "--format", "--verbosity", "--billing-project",
                "--impersonate-service-account", "--access-token-file", "--flags-file", "--flatten",
                "--trace-token", "--filter", "--secret", "--location"}),
    "op": ({"--cache", "--debug", "--iso-timestamps", "--no-color", "--help", "-h", "--no-newline", "-n",
            "--force", "-f"},
           {"--account", "--config", "--encoding", "--format", "--session", "--vault", "--fields",
            "--out-file", "-o", "--file-mode"}),
}


def _lex(command: str) -> list[str] | None:
    """Tokenize like a shell; None when the quotes do not balance."""
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>()\n")
        lexer.whitespace = " \t\r"
        lexer.whitespace_split = True
        lexer.commenters = "#"
        return list(lexer)
    except ValueError:
        return None


def _tokens(command: str) -> list[str]:
    tokens = _lex(command)
    return command.split() if tokens is None else tokens


@dataclass
class _Seg:
    """One simple command; safe means its output is captured by an enclosing $(...)."""
    tokens: list[str]
    safe: bool = False
    ok: bool = True  # False when a nested $(...) here could still be printed.
    piped: bool = False
    substs: list["_Seg"] = field(default_factory=list)
    upstream: "_Seg | None" = None  # The command that pipes into this one.
    script: str | None = None  # Shell text run by a wrapper; tokens is empty.


def _cmd_index(tokens: list[str]) -> int | None:
    for index, token in enumerate(tokens):
        if _ASSIGN.match(token) or Path(token).name in _WRAPPERS:
            continue
        return index
    return None


def _toks(text: str, strip_fd: bool, mark_fd: bool = False) -> list[str]:
    """Tokenize nested text; strip_fd removes (mark_fd marks) whitespace-free fd prefixes such as the 2 in 2>&1."""
    return _tokens(_blank_fd_prefixes(text, _FD if mark_fd else "") if strip_fd or mark_fd else text)


def _effective(tokens: list[str], strip_fd: bool = False) -> tuple[list[str], int, bool]:
    """Peel env wrappers: (command tokens, size of the untouched original tail, parsed from -S text)."""
    tail, is_text = len(tokens), False
    while True:
        index = _cmd_index(tokens)
        if index is None or Path(tokens[index]).name != "env":
            return tokens, tail, is_text
        args = tokens[index + 1:]
        wrapped = _env_wrapped(args, strip_fd)
        if wrapped is None:
            return tokens, tail, is_text
        consumed, text, from_text = wrapped
        tokens = text + args[consumed:]
        tail = min(tail, len(args) - consumed)
        is_text = is_text or from_text


def _redirected(tokens: list[str]) -> bool:
    """True when output goes anywhere but /dev/null or the captured stdout."""
    return any(t in (">", ">>", ">&", "&>", "&>>", ">|") and (tokens[i + 1:i + 2] or [""])[0] not in ("/dev/null", "1")
               for i, t in enumerate(tokens))


def _embedded(token: str) -> list[str]:
    """Return the bodies of $(...) substitutions that sit inside one (quoted) token."""
    found, start = [], 0
    while (index := token.find("$(", start)) >= 0:
        depth, end = 1, index + 2
        while end < len(token) and depth:
            depth += token[end] == "("
            depth -= token[end] == ")"
            end += 1
        found.append(token[index + 2:end - 1 if depth == 0 else end])
        start = end
    return found


def _strip_embedded(token: str) -> str:
    for body in _embedded(token):
        token = token.replace("$(" + body + ")", "").replace("$(" + body, "")
    return token


def _assigns(tokens: list[str]) -> bool:
    """True when the last token is a shell VAR=... assignment, not an argument of another command."""
    if not tokens or not _ASSIGN.match(tokens[-1]):
        return False
    before = _command_first(tokens[:-1])[0]
    index = _cmd_index(before)
    if index is None:
        return not any(Path(t).name in _WRAPPERS - {"sudo", "time"} for t in before)
    args = before[index + 1:]
    if before[index] in _DECLARERS:
        return not any(re.fullmatch(r"-[A-Za-z]*p[A-Za-z]*", t) for t in args)  # -p prints the values.
    return Path(before[index]).name == "env" and _env_wrapped(args) is None


def _holds_capture(seg: _Seg) -> bool:
    """False when a segment prints, or when one that only assigns variables is piped or redirected."""
    rest = _effective(_command_first(seg.tokens)[0])[0]
    index = _cmd_index(rest)
    if index is None or rest[index] in _DECLARERS:
        return not seg.piped and not _redirected(seg.tokens)
    return Path(rest[index]).name not in _PRINTERS


def _command_first(tokens: list[str]) -> tuple[list[str], list[str]]:
    """Return (command words without leading shell keywords, every redirect in order)."""
    words: list[str] = []
    redirects: list[str] = []
    pos = 0
    while pos < len(tokens):
        end = pos + tokens[pos].startswith(_FD)
        if end >= len(tokens) or tokens[end] not in _REDIRECTS:
            words.append(tokens[pos])
            pos += 1
            continue
        while end < len(tokens) and tokens[end] in _REDIRECTS:
            end += 1
        redirects += tokens[pos:end + 1]
        pos = end + 1
    while (index := _cmd_index(words)) is not None and words[index] in _KEYWORDS:
        del words[index]
    return words, redirects


def _xargs_command(args: list[str]) -> int | None:
    """Return the index of the command xargs runs; None when an unknown flag hides it."""
    index = 0
    while index < len(args) and args[index].startswith("-") and args[index] != "-":
        flag = args[index]
        index += 1
        if flag == "--":
            break
        if flag.startswith("--"):
            if flag in _XARGS_LONG_VALUE:
                index += 1
            elif "=" not in flag and flag not in _XARGS_LONG_BOOL:
                return None
            continue
        for pos, char in enumerate(flag[1:], 2):
            if char in _XARGS_VALUE:
                index += pos == len(flag)
                break
            if char in "eil":
                break
            if char not in _XARGS_BOOL:
                return None
    return index


def _candidates(tokens: list[str], seg: _Seg, strip_fd: bool = False) -> tuple[list[_Seg], set[int]]:
    """Treat each token that names an inspected command as a command start (fail closed).

    Also returns the token positions that a nested wrapper has already inspected.
    """
    found: list[_Seg] = []
    handled: set[int] = set()
    seen: set[str] = set()
    for pos, token in enumerate(tokens):
        name = Path(token).name
        wrapped = _env_wrapped(_command_first(tokens[pos + 1:])[0]) if name == "env" else None
        if (name in _CLI_FLAGS or (name == "env" and wrapped is None)
                or (name in _ECHO | _READERS | _PG_CLIENTS | {"printenv"} and name not in seen)):
            seen.add(name)  # The first reader or echo already covers every later argument.
            found.append(_Seg(tokens[pos:], False, False, seg.piped, list(seg.substs)))
        elif token == "." and any(_env_path(t) for t in tokens[pos + 1:pos + 2]):
            found.append(_Seg(tokens[pos:pos + 2], False, False))
        elif not handled and (name in _SHELLS | {"eval", "xargs", "find"} or (wrapped is not None and wrapped[2])):
            handled = set(range(pos, len(tokens)))
            found.extend(_finish(_Seg(tokens[pos:], False, False, seg.piped, list(seg.substs)), strip_fd, True))
    return found, handled


def _unwrap(seg: _Seg, tokens: list[str], index: int, strip_fd: bool) -> tuple[list[_Seg], set[int]]:
    """Return the commands that a wrapper runs, and the token positions they cover. Their output is never safe."""
    name, first = Path(tokens[index]).name, index + 1
    rest = tokens[first:]

    def inner(words: list[str]) -> list[_Seg]:
        return _finish(_Seg(words, False, False, seg.piped, list(seg.substs)), strip_fd, True) if words else []

    def script(text: str) -> _Seg:
        return _Seg([], False, False, script=text)

    if name == "eval":
        return [script(" ".join(rest))], set(range(first, len(tokens)))
    if name == "xargs":
        skip = _xargs_command(rest)
        if skip is not None:
            return inner(rest[skip:]), set(range(first + skip, len(tokens)))
    if name == "find":
        env_file = next((t.strip("*") for t in rest if _env_path(t.strip("*"))), None)
        children: list[_Seg] = []
        handled: set[int] = set()
        pos = 0
        while pos < len(rest):
            pos += 1
            if rest[pos - 1] not in _FIND_EXEC:
                continue
            end = pos
            while end < len(rest) and rest[end] != ";" and rest[end - 1:end + 1] != ["{}", "+"]:
                end += 1
            children += inner([t.replace("{}", env_file) if env_file else t for t in rest[pos:end]])
            handled.update(range(first + pos, first + end))
            pos = end
        return children, handled
    if name in _SHELLS:
        # Without -c a shell runs its here-string and whatever text is piped in.
        scripts = [rest[i + 3] for i in range(len(rest) - 3) if rest[i:i + 3] == ["<"] * 3]
        source = seg.upstream
        while source is not None:
            start = _cmd_index(source.tokens)
            if start is not None and Path(source.tokens[start]).name in _ECHO:
                scripts.append(" ".join(source.tokens[start + 1:]))
            source = source.upstream
        return [script(text) for text in scripts], set()
    if (name in _RUNNERS | _SCRIPT_RUNNERS or name == "xargs" or name.startswith("-")
            or (name == "op" and _invokes("op", rest, "run"))):
        found, covered = _candidates(rest, seg, strip_fd)
        if name in _SCRIPT_RUNNERS:
            found += [script(t) for t in rest if re.search(r"\s", t)]
        return found, {first + pos for pos in covered}
    return [], set()


def _finish(seg: _Seg, strip_fd: bool = False, unwrap: bool = False) -> list[_Seg]:
    """Peel env and shell -c wrappers; every original token's $(...) bodies are still inspected.

    unwrap (secrets rule only) also peels shell keywords, eval, xargs, find -exec and other command runners.
    """
    redirects: list[str] = []
    if unwrap:
        words, redirects = _command_first(seg.tokens)
        seg.tokens = words + redirects
    originals = seg.tokens
    start = len(originals) - len(redirects)
    effective, tail, is_text = _effective(originals[:start], strip_fd)
    effective = effective + redirects
    start -= tail
    flows = not seg.piped and not _redirected(originals)  # stdout stays inside the wrapper's context
    clean, nested_ok = seg.safe and flows, seg.ok and flows
    index = _cmd_index(effective)
    children: list[_Seg] = []
    handled: set[int] = set()
    body_pos = None
    if is_text:
        children = _build(effective, clean, nested_ok, strip_fd, unwrap)
    elif index is not None and Path(effective[index]).name in _SHELLS:
        found = next((i + 1 for i, t in enumerate(effective)
                      if i > index and re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", t)), None)
        while found is not None and effective[found:found + 1] and effective[found][0:1] in ("-", "+"):
            found += 2 if re.fullmatch(r"[-+][A-Za-z]*o", effective[found]) else 1  # Options may follow -c.
        if found is not None and found < len(effective):
            body_pos = start + found
            children = ([_Seg([], clean, nested_ok, script=effective[found])] if unwrap else
                        _build(_toks(effective[found], strip_fd), clean, nested_ok, strip_fd))
    if unwrap and not is_text and body_pos is None and index is not None:
        children, handled = _unwrap(seg, effective, index, strip_fd)
    holds = seg.ok and _holds_capture(seg)
    extras: list[_Seg] = []
    for pos, token in enumerate(originals):
        if pos == body_pos or (is_text and pos >= start) or pos - start in handled or "$(" not in token:
            continue  # Already parsed as a wrapped command body, or nothing to parse.
        # Only a VAR=... assignment holds a capture; an argument of any command can expose it.
        safe = holds and _assigns(originals[:pos + 1])
        for body in _embedded(token):
            extras.extend(_build(_toks(body, strip_fd, unwrap), safe, safe, strip_fd, unwrap))
    if is_text or body_pos is not None:
        return children + extras
    seg.tokens = effective
    seg.substs.extend(extras)
    return [seg] + children + extras


def _build(tokens: list[str], inherited: bool = False, capture_ok: bool = True,
           strip_fd: bool = False, unwrap: bool = False) -> list[_Seg]:
    """Split tokens into simple commands; safe marks commands whose output a VAR=$(...) captures.

    capture_ok is False inside an enclosing context that can expose output, so nested captures stay unsafe.
    """
    if unwrap:
        tokens = [t if t.strip(";&|<>()\n") else t.replace("<&", "<") for t in tokens]  # <&3 is one redirect.
    tokens = [piece for token in tokens
              for piece in (_PUNCT.findall(token) if token and not token.strip(";&|<>()\n") else [token])]
    segs: list[_Seg] = []

    def new(flag: bool, ok: bool, piped: bool = False) -> _Seg:
        segs.append(_Seg([], flag, ok, piped))
        return segs[-1]

    current = new(inherited, capture_ok)
    frames: list[tuple[_Seg | None, bool, bool, int]] = []

    def flag() -> bool:
        return frames[-1][1] if frames else inherited

    def ok() -> bool:
        return frames[-1][2] if frames else capture_ok

    previous = ""
    for token in tokens:
        if token == "(":
            if previous.endswith("$"):
                safe = ok() and _assigns(current.tokens)
                frames.append((current, safe, safe, len(segs)))
                current = new(safe, safe)
            elif unwrap and previous in ("<", ">"):
                current.tokens.append("/dev/fd/63")  # <(...) is one word; the words after it belong to current.
                frames.append((current, flag(), ok(), len(segs)))
                current = new(flag(), ok())
            else:
                frames.append((None, flag(), ok(), len(segs)))
                current = new(flag(), ok())
        elif token == ")":
            outer, _, _, start = frames.pop() if frames else (None, inherited, capture_ok, len(segs))
            if outer is not None:
                outer.substs.extend(s for s in segs[start:] if s.tokens)
                current = outer
            else:
                current = new(flag(), ok())
        elif token in (";", "&&", "||", "|", "&") or token.isspace():
            if token == "|":
                current.piped = True
            upstream = current if token == "|" else None if current.tokens else current.upstream
            current = new(flag(), ok(), token == "|")
            current.upstream = upstream
        else:
            current.tokens.append(token)
        previous = token
    find: list[str] | None = None
    for seg in segs:
        if seg.substs and not _holds_capture(seg):
            for subst in seg.substs:
                subst.safe = subst.ok = False
        if unwrap and seg.tokens:
            words, redirects = _command_first(seg.tokens)
            seg.tokens = words + redirects
            # An escaped ; ( or ) splits one find command; join its later predicates and -exec actions again.
            start = next((i for i, t in enumerate(words) if Path(t).name == "find"), None)
            if find is not None and seg.tokens and seg.tokens[0].startswith(("-", ",")):
                find = seg.tokens = find + [";"] + seg.tokens
            elif start is not None:
                find = seg.tokens[start:]
    return [out for seg in segs if seg.tokens for out in _finish(seg, strip_fd, unwrap)]


def _segments(tokens: list[str], strip_fd: bool = False) -> list[list[str]]:
    return [seg.tokens for seg in _build(tokens, strip_fd=strip_fd)]


def _git_try(cwd: Path, *args: str, selectors: tuple[str, ...] = ()) -> str | None:
    """Run one bounded git probe from cwd, replaying the original selectors; None means failure."""
    try:
        result = subprocess.run(["git", *selectors, *args], cwd=str(cwd), capture_output=True,
                                text=True, timeout=1, check=False)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git_output(cwd: Path, *args: str, selectors: tuple[str, ...] = ()) -> str:
    return _git_try(cwd, *args, selectors=selectors) or ""


def _env_path(value: str) -> bool:
    name = Path(value).name
    return name == ".env" or (name.startswith(".env.") and not
                              name.endswith((".example", ".template", ".sample")))


def _safe_sink(tokens: list[str], cwd: Path) -> bool:
    # Only git-confirmed ignored files qualify as safe destinations.
    if any(t in tokens for t in (">&", "&>", "&>>")):
        return False
    destination = None
    for index, token in enumerate(tokens[:-1]):
        if token in (">", ">>"):
            if index and (tokens[index - 1] in ("1", "2") or tokens[index - 1].startswith(_FD)):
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


def _env_wrapped(args: list[str], strip_fd: bool = False) -> tuple[int, list[str], bool] | None:
    """Return (tokens consumed by env, tokens parsed from -S text, came from -S); None when env runs nothing."""
    skip = False
    for index, token in enumerate(args):
        if skip:
            skip = False
        elif token in ("-u", "--unset", "-C", "--chdir"):
            skip = True
        elif token in ("-S", "--split-string"):
            return (index + 2, _toks(args[index + 1], strip_fd), True) if index + 1 < len(args) else None
        elif token.startswith("--split-string="):
            return index + 1, _toks(token.split("=", 1)[1], strip_fd), True
        elif token.startswith("-S") and len(token) > 2:
            return index + 1, _toks(token[2:], strip_fd), True
        elif token.startswith("-") or _ASSIGN.match(token):
            continue
        else:
            return index, [], False
    return None


def _flag_value(tokens: list[str], short: str, long: str, value: str) -> bool:
    return any((t in (short, long) and i + 1 < len(tokens) and tokens[i + 1] == value)
               or t in (f"{long}={value}", f"{short}={value}") for i, t in enumerate(tokens))


def _cli_subcommands(cli: str, sub: list[str], max_words: int) -> tuple[list[str], bool]:
    """Return up to max_words leading subcommand words of a CLI, skipping its known flags.

    The bool is True when an unknown flag or a shell expansion hides where the next word starts.
    """
    boolean, value = _CLI_FLAGS[cli]
    words: list[str] = []
    index = 0
    while index < len(sub) and len(words) < max_words:
        token = sub[index]
        index += 1
        if token in value:
            index += 1
        elif token in boolean or token == "--" or re.match(r"--[A-Za-z][\w-]*=", token):
            continue
        elif token[:2] in value and not token.startswith("--"):
            continue  # A short flag with its value attached, such as -ojson.
        elif token.startswith(("-", "—", "–", "$", chr(96))):
            return words, True
        else:
            words.append(token)
    return words, False


def _invokes(cli: str, sub: list[str], *target: str) -> bool:
    """True when sub (the arguments of cli) runs the target subcommand; an ambiguous parse fails closed."""
    words, ambiguous = _cli_subcommands(cli, sub, len(target))
    if words != list(target[:len(words)]):
        return False
    if not ambiguous:
        return len(words) == len(target)
    remaining = iter(sub)
    return all(word in remaining for word in target)


def _is_op_read(tokens: list[str]) -> bool:
    index = _cmd_index(tokens)
    return index is not None and Path(tokens[index]).name == "op" and _invokes("op", tokens[index + 1:], "read")


def _secret_seg(seg: _Seg, cwd: Path) -> bool:
    part = seg.tokens
    index = _cmd_index(part)
    if index is None or Path(part[index]).stem == "sync_secret":
        return False
    name, sub = Path(part[index]).name, _command_first(part)[0][index + 1:]  # Redirects are not arguments.
    capture = seg.safe and not seg.piped and not _redirected(part)  # Only a plain $(...) capture is safe.
    joined = " ".join(_strip_embedded(t) for t in part)
    if (name in _READERS or part[index] == ".") and any(_env_path(t) for t in part[index + 1:]):
        return True
    if name == "xargs":
        options = sub[:_xargs_command(sub)]
        if (any(_env_path(re.sub(r"^(?:--arg-file=|-[0rtpxo]*a)", "", t)) for t in options)
                or any(t == "<" and _env_path(part[i + 1]) for i, t in enumerate(part[:-1]))):
            return True  # xargs turns the file into arguments of a command.

    def runs(cli: str, *target: str) -> bool:
        return name == cli and _invokes(cli, sub, *target)

    if runs("op", "signin"):
        return True  # Desktop integration authenticates directly.
    if re.search("[—–]", joined) and (runs("az", "keyvault") or runs("gcloud", "secrets")
                                      or any(runs("op", word) for word in ("read", "item", "run"))):
        return True  # Typographic dashes silently change what the CLI parses.
    if any(runs("az", "keyvault", "secret", verb) for verb in ("set", "import")):
        if any(_is_op_read(s.tokens) for s in seg.substs) or not _flag_value(part, "-o", "--output", "none"):
            return True
    if any(runs("az", "keyvault", "secret", verb) for verb in ("show", "list", "download", "backup")):
        name_only = any((t == "--query" and i + 1 < len(part) and part[i + 1] == "name")
                        or t == "--query=name" for i, t in enumerate(part))
        has_query = any(t == "--query" or t.startswith("--query=") for t in part)
        captured = capture and has_query and _flag_value(part, "-o", "--output", "tsv")
        if not (name_only or captured or _safe_sink(part, cwd)):
            return True
    if runs("op", "read") or runs("op", "item", "get") or runs("gcloud", "secrets", "versions", "access"):
        if not (capture or _safe_sink(part, cwd)):
            return True
    if name in _PG_CLIENTS and (re.search(r"postgres(?:ql)?://|password=", joined, re.I)
                                or re.search(r"\$\{?(?:DSN|DATABASE_URL|CONN)\b", joined)):
        return True
    if name == "printenv":
        args = []
        for token in sub:
            if not token.startswith("-"):
                args.append(token)
        if any(re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", t) and _SECRET_VAR.search(t) for t in args):
            return True
        if not args and not _safe_sink(part, cwd):
            return True
    if name == "env" and _env_wrapped(sub) is None and not _safe_sink(part, cwd):
        return True  # Bare env prints every variable; wrapped commands are unwrapped by _build.
    if name in _ECHO:
        if any(_SECRET_VAR.search(v) for v in re.findall(r"\$\{?([A-Za-z_][A-Za-z_0-9]*)", joined)):
            return True
    return False


_INERT_HEREDOC_CMDS = {"cat", "tee"}
_QUOTED_HEREDOC = re.compile(
    r"<<(-?)\s*(?:'([^'\n]+)'|\"([^\"\n]+)\"|\\([^\s;&|<>()\n]+))"
)


def _strip_inert_quoted_heredocs(command: str) -> str:
    """Drop inert literal bodies of quoted heredocs fed to plain cat/tee commands.

    Quoted POSIX heredocs (<<'DELIM', <<"DELIM", <<\\DELIM) perform zero shell
    expansion; when the receiving command is plain cat/tee (not piped, not inside
    command substitution, and not a shell/interpreter), its body cannot execute
    commands or expand secrets. The header line and any trailing commands stay
    intact, and unclosed or unquoted heredocs are kept verbatim (fail closed).
    """
    if "<<" not in command or "\n" not in command:
        return command
    lines = command.split("\n")
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        out.append(line)
        index += 1
        if "<<" not in line or "$(" in line or "`" in line or "|" in line:
            continue
        # Only strip when every << on this line is a quoted heredoc (not <<< here-string or unquoted <<EOF).
        raw_ops = re.findall(r"<<<?", line)
        heredoc_ops = [op for op in raw_ops if op == "<<"]
        matches = list(_QUOTED_HEREDOC.finditer(line))
        if not heredoc_ops or len(matches) != len(heredoc_ops):
            continue
        segs = _build(_tokens(line))
        heredoc_segs = [
            seg for seg in segs
            if any(tok == "<<" for tok in seg.tokens)
            or any(pair == ("<", "<") for pair in zip(seg.tokens, seg.tokens[1:]))
        ]
        if not heredoc_segs:
            continue
        inert = True
        for seg in heredoc_segs:
            if seg.piped or seg.safe:
                inert = False
                break
            eff, _, _ = _effective(seg.tokens)
            cmd_idx = _cmd_index(eff)
            if cmd_idx is None or Path(eff[cmd_idx]).name not in _INERT_HEREDOC_CMDS:
                inert = False
                break
        if not inert:
            continue
        # Scan forward for every closing delimiter in order; if any is unclosed, keep verbatim.
        cursor = index
        closed = True
        for match in matches:
            strip_tabs = bool(match.group(1))
            delim = match.group(2) or match.group(3) or match.group(4) or ""
            found_end = None
            for scan in range(cursor, len(lines)):
                candidate = lines[scan].lstrip("\t") if strip_tabs else lines[scan]
                if candidate == delim:
                    found_end = scan + 1
                    break
            if found_end is None:
                closed = False
                break
            cursor = found_end
        if closed:
            index = cursor
    return "\n".join(out)


_MAX_SECRET_DEPTH = 4
_RAW_BACKTICK = re.compile(r"\x60\s*(?:op\s+(?:read|item\s+get|signin)|az\s+keyvault\s+secret"
                           r"|gcloud\s+secrets\s+versions\s+access)")
# A leading VAR=$(cli ...) in a line that cannot be tokenized; it is a capture unless the line pipes or redirects.
_LOOSE_CAPTURE = re.compile(r"\s*(?:(?:export|local|readonly|declare|typeset)\s+)?[A-Za-z_]\w*=\"?\$\(\s*"
                            r"(?:op|az|gcloud)\s[^()|<>]*\)(?=[^|<>]*$)")
# A backslash-newline joins two lines, but not at the end of a comment.
_CONTINUED = re.compile(r"(?m)^([^#\n]*?(?<!\\)(?:\\\\)*)\\\n")


def _loose_segs(command: str) -> list[_Seg]:
    """Inspect each line on its own, because the quote state that earlier lines leave is unreliable."""
    found: list[_Seg] = []
    for line in command.splitlines():
        if "\n" in command and _lex(line) is not None:
            found.append(_Seg([], script=line))
            closing = re.match(r"[^'\"]*(['\"])\s*[;&|]", line)
            if closing:  # The first quote ends a string from an earlier line, so read the line from inside it too.
                found.append(_Seg([], script=closing[1] + line + closing[1]))
        elif not line.lstrip().startswith("#"):
            line = re.sub(r"\$(?=\()|[();&|\"'\x60]", " ", _LOOSE_CAPTURE.sub("", line, count=1))
            line = re.sub(r"(?<!\S)(\d+)(?=[<>])", lambda m: _FD + m[1], line)
            words, redirects = _command_first(re.sub(r"([<>])", r" \1 ", line).split())
            # Prose often ends with the word env; only a leading one is a command.
            found.extend(s for s in _candidates(words + redirects, _Seg([]))[0]
                         if s.tokens[:1] != ["env"] or words[0] == "env")
    return found


def _secret_command(command: str, cwd: Path, _depth: int = 0, safe: bool = False, ok: bool = True) -> bool:
    """True when the command can expose a secret; safe and ok describe the context of a nested shell text."""
    if _depth > _MAX_SECRET_DEPTH:
        return True  # Nested too deep to inspect: fail closed.
    command = _CONTINUED.sub(r"\1", _strip_inert_quoted_heredocs(command))
    masked, bodies = _mask_backticks(command)
    if any(_secret_command(body, cwd, _depth + 1) for body in bodies):
        return True  # Backtick capture is never safe; ask for $(...).
    tokens = _lex(masked)
    segs = _build(_toks(masked, False, True), safe, ok, unwrap=True)
    if tokens is None or any("<<" in t.replace("<<<", "") and not t.strip(";&|<>()\n") for t in tokens):
        # Quotes in a heredoc body are literal, so the quote state after them is unreliable.
        if _RAW_BACKTICK.search(command):
            return True
        segs += _loose_segs(command)
    # A \` inside a double-quoted script reaches the inner shell as a live backtick.
    return any(_secret_seg(seg, cwd) if seg.script is None else
               _secret_command(seg.script.replace("\\\x60", "\x60"), cwd, _depth + 1, seg.safe, seg.ok)
               for seg in segs)


def _destructive_reason(cwd: Path, selectors: tuple[str, ...] = (), dynamic: bool = False) -> str:
    reason = "This git command discards local work."
    if dynamic:
        return reason  # The repository cannot be probed from an unexpanded shell value.
    unpushed = _git_try(cwd, "rev-list", "--count", "@{u}..HEAD", selectors=selectors)
    if unpushed is None:
        unpushed = _git_try(cwd, "rev-list", "--count", "HEAD", "--not", "--remotes", selectors=selectors)
    status = _git_try(cwd, "--no-optional-locks", "status", "--porcelain", selectors=selectors)
    context = ([f"unpushed={unpushed}"] if unpushed is not None else []) + (
        [f"dirty={'yes' if status else 'no'}"] if status is not None else [])
    return f"{reason} Context: {' '.join(context)}." if context else reason


def _commit_identity(cwd: Path, inline_email: str, dynamic: bool, domain: str,
                     selectors: tuple[str, ...] = ()) -> GuardrailDecision | None:
    if not inline_email and dynamic:
        return GuardrailDecision("deny", "git_commit_identity",
                                 "A git -C, --git-dir or --work-tree value contains a shell expansion; "
                                 "write it literally so the commit identity can be checked.")
    email = inline_email or _git_output(cwd, "config", "user.email", selectors=selectors)
    if not email.lower().endswith(domain.lower()):
        return GuardrailDecision("ask", "git_commit_identity",
                                 f"The commit email is {email or 'unset'}; the required domain is {domain}.")
    return None


def _git_decision(command: str, cwd: Path, spec: GuardrailsSpec) -> GuardrailDecision:
    """Check every git segment; a deny anywhere beats an ask, and an ask beats allow."""
    command = _strip_inert_quoted_heredocs(command)
    pending: GuardrailDecision | None = None
    for part in _segments(_tokens(command)):
        try:
            index = next(i for i, t in enumerate(part) if Path(t).name == "git") + 1
        except StopIteration:
            continue
        repo = cwd
        inline_email, selector_args, selector_values = "", [], []
        while index < len(part) and part[index].startswith("-"):
            option, step = part[index], 1
            if option in ("-C", "-c", "--git-dir", "--work-tree") and index + 1 < len(part):
                value, step = part[index + 1], 2
                if option == "-c":
                    if value.lower().startswith("user.email="):
                        inline_email = value.split("=", 1)[1]
                else:
                    selector_args += [option, value]
                    selector_values.append(value)
                    if option == "-C":
                        repo = (repo / value).resolve()
            elif option.startswith(("--git-dir=", "--work-tree=")):
                selector_args.append(option)
                selector_values.append(option.split("=", 1)[1])
            elif option.startswith("-C") and len(option) > 2:
                selector_args.append(option)
                selector_values.append(option[2:])
                repo = (repo / option[2:]).resolve()
            index += step
        if index >= len(part):
            continue
        # Git resolves -C, --git-dir and --work-tree itself when the probes replay them in order.
        selectors = tuple(selector_args)
        dynamic = any("$" in value or "\x60" in value for value in selector_values)
        subcommand, args = part[index], part[index + 1:]
        if ((subcommand == "reset" and "--hard" in args)
                or (subcommand == "clean" and any(
                    t == "--force" or (t.startswith("-") and not t.startswith("--") and set(t[1:]) & set("fdx"))
                    for t in args))
                or (subcommand == "checkout" and "--" in args and "." in args)
                or (subcommand == "branch" and "-D" in args)):
            pending = pending or GuardrailDecision("ask", "git_destructive", _destructive_reason(cwd, selectors, dynamic))
            continue
        if subcommand == "commit" and spec.required_commit_email_domain:
            decision = _commit_identity(cwd, inline_email, dynamic, spec.required_commit_email_domain, selectors)
            if decision is not None and decision.action == "deny":
                return decision
            pending = pending or decision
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
        if force and spec.deny_all_force_push:
            return GuardrailDecision("deny", "git_force_push", "Force push is denied on every branch.")
        if force:
            pending = pending or GuardrailDecision("ask", "git_force_push",
                                                   "Force push rewrites remote history on this branch.")
            continue
        needs_branch = not refs or any(dest in ("HEAD", "") for dest in destinations)
        if not protected and needs_branch and not any(t in args for t in ("--all", "--mirror", "--tags")):
            # An unexpanded shell value cannot be probed, so a bare push is treated as protected.
            protected = dynamic or _git_output(cwd, "symbolic-ref", "--quiet", "--short", "HEAD",
                                               selectors=selectors) in spec.protected_branches
        if "--all" in args or "--mirror" in args or any("*" in r for r in refs):
            protected = True
        if protected:
            repo_name = repo.resolve().name
            if spec.allow_push_main_repos and not dynamic:
                toplevel = _git_output(cwd, "rev-parse", "--show-toplevel", selectors=selectors)
                if toplevel:
                    repo_name = Path(toplevel).name
            if repo_name not in spec.allow_push_main_repos:
                return GuardrailDecision("deny", "git_push_protected", "Direct pushes to protected branches are blocked.")
    return pending or _ALLOW


def _resolve(value: str, base: Path) -> Path:
    return (base / Path(value).expanduser()).resolve()


# Shared Pitloop state (handoffs, inboxes) lives here under the projects directory. It is not a
# project, so it never names a project owner. This is a fixed name, not a profile setting.
_PITLOOP_STATE_DIR_NAME = ".pitloop"


def _launch_scope(env: Mapping[str, str] | None) -> tuple[str | None, str | None]:
    """Return (role, project) from the hook process's own launch environment only.

    Never read from tool-call payloads, command text, or shell `VAR=val` prefixes.
    Raises config.SettingConflictError when a PITLOOP_<X> / OCX_<X> pair disagrees.
    """
    source = os.environ if env is None else env
    role = config.resolve_setting("ROLE", env=source, warn=False)
    project = config.resolve_setting("PROJECT", env=source, warn=False)
    return ((role or "").strip().lower() or None,
            (project or "").strip().removesuffix("-worktrees") or None)


def _conflict_reason(exc: config.SettingConflictError, check: str) -> str:
    first, second = exc.names
    return (f"Launch environment conflict: {first} and {second} are both set and differ "
            f"(values are not shown). Denying because the {check} fails closed; unset one of them.")


def _role_decision(paths: list[str], cwd: Path, spec: RoleBoundariesSpec,
                   env: Mapping[str, str] | None = None) -> GuardrailDecision:
    """Allow a write only when its role boundary allows it.

    A cwd that names a project governs alone: the launch environment can neither widen nor narrow
    it. The launch-env role and project apply only when cwd names no project (the projects
    directory, its shared state directory, or a cwd outside the projects directory). A conflicting
    PITLOOP_<X> / OCX_<X> pair always fails closed.
    """
    if not spec.workspace_root or not paths:
        return _ALLOW
    root = Path(spec.workspace_root).expanduser().resolve()
    projects = _resolve(spec.projects_dir, root) if spec.projects_dir else None
    master_only = [_resolve(f, root) for f in spec.master_only_files]

    def owner(path: Path) -> str | None:
        if projects is None or not path.is_relative_to(projects):
            return None
        parts = path.relative_to(projects).parts
        if not parts or parts[0] == _PITLOOP_STATE_DIR_NAME:
            return None
        return parts[0].removesuffix("-worktrees")

    def scope(path: Path) -> tuple[str | None, bool, str]:
        target = owner(path)
        is_master_only = any(path == f or path.is_relative_to(f) for f in master_only)
        text = (f"project {target}" if target is not None
                else "a master-only file" if is_master_only else "shared workspace files")
        return target, is_master_only, text

    # The cwd boundary. A cwd outside the workspace adds no limit of its own.
    in_root = cwd.is_relative_to(root)
    project = owner(cwd) if in_root else None
    # The projects directory itself (or its shared state directory) is a projects-root session. It
    # never gets master rights. With no launch-env project it is unscoped and may write inside no
    # project; a launch-env project scopes it to that one project.
    projects_root = in_root and not project and projects is not None and cwd.is_relative_to(projects)
    master = (in_root and not project and not projects_root
              and any(cwd.is_relative_to(_resolve(d, root)) for d in spec.master_dirs))
    if project:
        cwd_role = f"project session for {project}"
    elif projects_root:
        cwd_role = "unscoped projects-root session"
    elif master:
        cwd_role = "master session"
    else:
        cwd_role = "no workspace role"

    try:
        env_role, env_project = _launch_scope(env)
    except config.SettingConflictError as exc:
        first = _resolve(paths[0], cwd)
        return GuardrailDecision("deny", "role_boundary", _conflict_reason(exc, "role-boundary check")
                                 + f" Detected role: {cwd_role} (from cwd). cwd: {cwd}. "
                                 f"Target: {scope(first)[2]} ({first}).")
    launch = ", ".join(part for part in (env_role and f"role {env_role}", env_project and f"project {env_project}")
                       if part) or "not set"
    if project and launch != "not set":
        launch += " (not used: cwd names a project, so cwd alone decides)"
        env_role = env_project = None
    detected = f"{cwd_role} (from cwd); launch env: {launch}"

    for raw in paths:
        path = _resolve(raw, cwd)
        target, is_master_only, target_scope = scope(path)
        why = ""
        if project and target not in (None, project):
            why = f"a project session may write only to project {project}"
        elif project and is_master_only:
            why = "a project session may not write master-only files"
        elif projects_root and target is not None and target != env_project:
            why = ("an unscoped projects-root session may not write inside any project" if not env_project
                   else f"a projects-root session may write only to its launch-env project {env_project}")
        elif projects_root and is_master_only:
            why = "an unscoped projects-root session may not write master-only files"
        elif master and target is not None:
            why = "the master session may not write inside a project"
        elif env_project and target not in (None, env_project):
            why = f"the launch environment limits writes to project {env_project}"
        elif env_project and is_master_only:
            why = f"the launch environment limits writes to project {env_project}"
        elif env_role == "master" and target is not None:
            why = "the launch-env master role may not write inside a project"
        if why:
            return GuardrailDecision("deny", "role_boundary",
                f"Role boundary: {why}. Detected role: {detected}. cwd: {cwd}. "
                f"Target: {target_scope} ({path}).")
    return _ALLOW


def _sender_role(cwd: Path, spec: RoleBoundariesSpec, env: Mapping[str, str] | None = None) -> str:
    """Return project, master or other; other also covers disabled or unmatched boundaries.

    A cwd that names a project is always project, whatever the launch environment says. Elsewhere
    the role comes from cwd, and the launch environment can only lower it to other, never raise
    it. The projects directory itself is never master. Raises config.SettingConflictError when a
    PITLOOP_<X> / OCX_<X> pair disagrees, also when cwd names a project.
    """
    if not spec.enabled or not spec.workspace_root:
        return "other"
    env_role, env_project = _launch_scope(env)
    root = Path(spec.workspace_root).expanduser().resolve()
    if not cwd.is_relative_to(root):
        return "other"
    projects = _resolve(spec.projects_dir, root) if spec.projects_dir else None
    if projects is not None and cwd.is_relative_to(projects):
        parts = cwd.relative_to(projects).parts
        if not parts or parts[0] == _PITLOOP_STATE_DIR_NAME:
            return "other"  # unscoped projects root or shared state: never master, never a project
        return "project"  # cwd names a project, so cwd alone decides
    if any(cwd.is_relative_to(_resolve(d, root)) for d in spec.master_dirs):
        if env_project or (env_role and env_role != "master"):
            return "other"
        return "master"
    return "other"


_HERDR_GLOBAL_VALUE = {"--session", "-s", "--format"}
_HERDR_PROMPT_VALUE = {"--pane", "--timeout", "--source", "--session", "--agent"}
_REDIRECTS = {">", ">>", ">&", "&>", "&>>", ">|", "<"}


def _blank_fd_prefixes(command: str, mark: str = "") -> str:
    """Blank unquoted fd digits written directly against < or > (the 2 in 2>&1); a spaced "30 >" stays.
    With mark, keep the digits and put mark before them.

    Quote state follows shlex: an unquoted # starts a comment that runs to the end of the line.
    """
    out: list[str] = []
    quote, index = "", 0
    while index < len(command):
        char = command[index]
        if quote:
            if char == "\\" and quote == '"' and index + 1 < len(command):
                out.append(command[index:index + 2])
                index += 2
                continue
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif char == "#":
            end = command.find("\n", index)
            end = len(command) if end < 0 else end + 1
            out.append(command[index:end])
            index = end
            continue
        elif char == "\\" and index + 1 < len(command):
            out.append(command[index:index + 2])
            index += 2
            continue
        elif char.isdigit() and (index == 0 or command[index - 1].isspace() or command[index - 1] in ";&|()"):
            end = index
            while end < len(command) and command[end].isdigit():
                end += 1
            digits = command[index:end]
            if end < len(command) and command[end] in "<>":
                digits = mark + digits if mark else " " * (end - index)
            out.append(digits)
            index = end
            continue
        out.append(char)
        index += 1
    return "".join(out)


def _strip_redirects(tokens: list[str]) -> list[str]:
    """Drop shell redirection operators and one destination each; keep the rest in order."""
    kept: list[str] = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token not in _REDIRECTS:
            kept.append(token)
            index += 1
            continue
        while index < len(tokens) and tokens[index] in _REDIRECTS:
            index += 1
        index += 1  # The single destination argument (file or fd).
    return kept


def _herdr_messages(command: str) -> list[tuple[str, str]]:
    """Return (target, body) for each herdr agent prompt or pane send-text segment."""
    found: list[tuple[str, str]] = []
    for seg_tokens in _segments(_toks(command, True), strip_fd=True):
        start = _cmd_index(seg_tokens)
        if start is None or Path(seg_tokens[start]).name != "herdr":
            continue
        tokens = _strip_redirects(seg_tokens[start + 1:])
        pos = 0
        while pos < len(tokens) and tokens[pos].startswith("-"):
            pos += 2 if tokens[pos] in _HERDR_GLOBAL_VALUE else 1
        words = tokens[pos:]
        if len(words) < 2 or (words[0], words[1]) not in (("agent", "prompt"), ("pane", "send-text")):
            continue
        prompt = words[0] == "agent"
        rest, pos = words[2:], 0
        while pos < len(rest) and rest[pos].startswith("-"):
            pos += 2 if prompt and rest[pos] in _HERDR_PROMPT_VALUE else 1
        rest = rest[pos:]
        if rest:
            found.append((rest[0], " ".join(rest[1:])))
    return found


_HERDR_PANE_CLOSE_VALUE = {"--pane", "--session", "-s", "--format", "--timeout"}


def _session_value(token: str) -> tuple[str, bool] | None:
    """Return (inline value, True) for --session=x / -s=x, else None."""
    for prefix in ("--session=", "-s="):
        if token.startswith(prefix):
            return token[len(prefix):], True
    return None


def _mask_backticks(command: str) -> tuple[str, list[str]]:
    """Return (masked, bodies): each backtick substitution becomes one placeholder token so | or ; inside cannot
    split a segment, and its inner command text is returned so the caller can inspect it too.

    Tracks quotes and escapes like shlex: a backtick in single quotes is literal; an unclosed span runs to the end.
    """
    tick, out, bodies, quote, index, word_start = chr(96), [], [], "", 0, True
    while index < len(command):
        char = command[index]
        if char == "\\" and quote != "'" and index + 1 < len(command):
            out.append(command[index:index + 2])
            index += 2
            word_start = False
            continue
        if char == "#" and not quote and word_start:
            end = command.find("\n", index)
            end = len(command) if end < 0 else end + 1
            out.append(command[index:end])  # An unquoted comment is never executed: keep it, extract nothing.
            index = end
            word_start = True
            continue
        if char == tick and quote != "'":
            index += 1
            begin = index
            while index < len(command) and command[index] != tick:
                index += 2 if command[index] == "\\" else 1
            bodies.append(re.sub(r"\\([\\`$])", r"\1", command[begin:index]))
            index += 1
            out.append(tick + "SUB" + tick)
            word_start = False
            continue
        if char in "'\"" and quote in ("", char):
            quote = "" if quote else char
        out.append(char)
        index += 1
        word_start = not quote and (char.isspace() or char in ";&|(")
    return "".join(out), bodies


def _herdr_pane_closes(command: str, _depth: int = 0) -> list[tuple[str | None, str]]:
    """Return (session_arg, pane_target) for each `herdr ... pane close` segment.

    The target is "--current" when no pane id is given.
    """
    if _depth == 0:
        command = _strip_inert_quoted_heredocs(command)
    found: list[tuple[str | None, str]] = []
    masked, bodies = _mask_backticks(command)
    if bodies and _depth >= 4:
        return [(None, chr(96))]  # Substitutions nested too deep to inspect: fail closed.
    for body in bodies:
        found.extend(_herdr_pane_closes(body, _depth + 1))
    for seg_tokens in _segments(_toks(masked, True), strip_fd=True):
        start = _cmd_index(seg_tokens)
        if start is None or Path(seg_tokens[start]).name != "herdr":
            continue
        tokens = _strip_redirects(seg_tokens[start + 1:])
        session: str | None = None
        pos = 0
        while pos < len(tokens) and tokens[pos].startswith("-"):
            inline = _session_value(tokens[pos])
            if inline:
                session = inline[0]
                pos += 1
            elif tokens[pos] in _HERDR_GLOBAL_VALUE:
                if tokens[pos] in ("--session", "-s") and pos + 1 < len(tokens):
                    session = tokens[pos + 1]
                pos += 2
            else:
                pos += 1
        words = tokens[pos:]
        if len(words) < 2 or (words[0], words[1]) != ("pane", "close"):
            # An unquoted expansion with spaces (`cat s`) splits into extra tokens and shifts the
            # subcommand; fail closed on a bare "pane close" pair inside such a segment.
            if any("$" in t or "`" in t for t in tokens) and any(
                    pair == ("pane", "close") for pair in zip(tokens, tokens[1:])):
                found.append((None, "--current"))
            continue
        rest, target, index = words[2:], "", 0
        while index < len(rest):
            token = rest[index]
            inline = _session_value(token)
            if inline:
                session = inline[0]
            elif token in ("--session", "-s") and index + 1 < len(rest):
                session = rest[index + 1]
                index += 1
            elif token == "--pane" and index + 1 < len(rest):
                target = rest[index + 1]
                index += 1
            elif token.startswith("--pane="):
                target = token[len("--pane="):]
            elif token == "--current":
                target = target or "--current"
            elif token in _HERDR_PANE_CLOSE_VALUE:
                index += 1
            elif not token.startswith("-") and not target:
                target = token
            index += 1
        found.append((session, target or "--current"))
    return found


_POOL_PANE_REASON = DEFAULT_POOL_PANE_REASON  # Neutral core text; guardrail_rules.toml may override it.


def _herdr_json(runner: Callable[..., Any], args: list[str], key: str, timeout: float) -> list[Any] | None:
    """Run one herdr query; None unless it exits 0 within the timeout with JSON holding a list at result.<key>."""
    try:
        done = runner(["herdr", *args], capture_output=True, text=True, timeout=timeout)
        if done.returncode != 0 or not isinstance(done.stdout, str):
            return None
        items = (json.loads(done.stdout).get("result") or {}).get(key)
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, AttributeError):
        return None
    return items if isinstance(items, list) else None


def _default_pool_panes(session: str | None, tab: str | None, timeout: float = 1.5,
                        runner: Callable[..., Any] | None = None) -> set[str] | None:
    """Pane ids of the executor pool; None (fail closed) on any timeout, non-zero exit, or bad JSON.

    Unlike herdr.inspect_executor_pool, no failure is folded into an empty pool.
    """
    from .herdr import _allowed_pool_sessions, resolve_pool_session, resolve_pool_tab
    runner = runner or subprocess.run
    needle = resolve_pool_tab(tab).strip().lower()
    allowed = _allowed_pool_sessions(resolve_pool_session(session))
    if not needle:
        return set()
    try:
        listing = runner(["herdr", "session", "list"], capture_output=True, text=True, timeout=timeout)
        if listing.returncode != 0 or not isinstance(listing.stdout, str):
            return None
    except (OSError, subprocess.SubprocessError):
        return None
    names = []
    for line in listing.stdout.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] != "name" and parts[1] == "running":
            names.append(parts[0])
    pane_ids: set[str] = set()
    for name in names:
        if allowed and name.lower() not in allowed:
            continue
        tabs = _herdr_json(runner, ["--session", name, "tab", "list"], "tabs", timeout)
        panes = _herdr_json(runner, ["--session", name, "pane", "list"], "panes", timeout)
        if tabs is None or panes is None:
            return None
        tab_ids = {t["tab_id"] for t in tabs if isinstance(t, dict) and isinstance(t.get("tab_id"), str)
                   and isinstance(t.get("label"), str) and needle in t["label"].lower()}
        for pane in panes:
            if isinstance(pane, dict) and pane.get("tab_id") in tab_ids and isinstance(pane.get("pane_id"), str):
                pane_ids.add(pane["pane_id"])
    return pane_ids


def _pool_pane_decision(command: str, pool_tab: str | None, pool_session: str | None,
                        pool_panes_fn: Callable[[str | None, str | None], set[str] | None] | None,
                        reason: str = _POOL_PANE_REASON) -> GuardrailDecision:
    """Deny closing a pool pane; fail closed on dynamic targets and failed lookups."""
    deny = GuardrailDecision("deny", "pool_pane_protect", reason)
    closes = _herdr_pane_closes(command)
    if not closes:
        return _ALLOW
    lookup = pool_panes_fn or _default_pool_panes
    for session_arg, target in closes:
        values = [target] if session_arg is None else [target, session_arg]
        if target == "--current" or any(not v or "$" in v or "`" in v for v in values):
            return deny
        # An explicit --session wins; otherwise the configured pool session applies.
        try:
            pool_ids = lookup(session_arg or pool_session, pool_tab)
        except Exception:
            pool_ids = None
        if pool_ids is None or target in pool_ids:
            return deny
    return _ALLOW


_ASK_LIKE = re.compile(r"\?|\b(?:please|relay|your yes|ruling|answer|need you)\b", re.I)
_ASK_HINT = (" Hint: this looks like an ask or relay — the inbox is read-later only, so resend with an "
             "[ESCALATION: ...] tag or message the peer directly. (Note: this hint checks redirected prompts only, "
             "not direct file edits to the inbox.)")


def _ask_hint(body: str) -> str:
    """Hint text when a redirected untagged prompt reads like an ask; fails open to no hint."""
    try:
        return _ASK_HINT if _ASK_LIKE.search(body) else ""
    except Exception:
        return ""


def _inbox_notice(gate: Any, spec: GuardrailsSpec, base: Path, body: str, fallback: str) -> GuardrailDecision:
    """Append one untagged notice line to the inbox, then deny; a failed write still denies."""
    inbox = Path(gate.inbox_path).expanduser()
    if not inbox.is_absolute():
        root = spec.role_boundaries.workspace_root
        inbox = (Path(root).expanduser() if root else base) / inbox
    line = " ".join(body.split())[:400]
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        inbox.parent.mkdir(parents=True, exist_ok=True)
        with inbox.open("a", encoding="utf-8") as handle:
            handle.write(f"- {stamp} | {base.name} | {line}\n")
    except OSError:
        return GuardrailDecision("deny", "escalation_gate", f"{fallback} The inbox write failed.")
    return GuardrailDecision("deny", "escalation_gate",
                             f"Untagged notice appended to {inbox} (pane not prompted). "
                             "Use a required escalation tag only for genuine escalations." + _ask_hint(body))


@functools.lru_cache(maxsize=64)
def _rx(pattern: str) -> re.Pattern[str]:
    """Compile a profile regex once; the loader has already proved it compiles."""
    return re.compile(pattern)


def _subagent_tier_decision(name: str, data: Mapping[str, Any], harness: str,
                            tier: SubagentTierSpec) -> GuardrailDecision:
    """Require cheap routine workers or a reason for a more expensive tier; the branch order is fixed."""
    pat, rule, msg = tier.patterns, tier.rules, tier.messages

    def deny(reason: str) -> GuardrailDecision:
        return GuardrailDecision("deny", "subagent_tier", reason)

    if name == "invoke_subagent":
        type_name = str(data.get("TypeName") or "").strip().lower()
        model = str(data.get("Model") or "").strip().lower()
        prompt = str(data.get("Prompt") or "").strip()
        frontier = bool(_rx(pat.frontier_reason).search(prompt))
        standard = bool(_rx(pat.standard_reason).search(prompt))
        if type_name in (t.strip().lower() for t in rule.invoke_subagent_exempt_types):
            return _ALLOW
        if rule.invoke_subagent_require_explicit_model and (not model or model == "inherit") and not frontier:
            return deny(msg.invoke_explicit_model)
        if type_name == rule.invoke_subagent_block_self_type.strip().lower() and not frontier:
            return deny(msg.invoke_block_self)
        if (type_name == rule.invoke_subagent_restricted_research_type.strip().lower()
                and model in (m.strip().lower() for m in rule.invoke_subagent_restricted_research_models)
                and not (frontier or standard)):
            return deny(msg.invoke_restricted_research)
        return _ALLOW

    def kind(value: str) -> str:
        return value.strip().casefold()

    atype = kind(str(data.get("subagent_type") or ""))
    model = str(data.get("model") or "").strip().split("[", 1)[0]
    description = str(data.get("description") or "").strip()
    prompt = str(data.get("prompt") or "").strip()
    frontier = bool(_rx(pat.frontier_reason).search(prompt))
    standard = bool(_rx(pat.standard_reason).search(prompt)) or frontier
    routine = bool(_rx(pat.routine_description).search(description))
    if _rx(pat.malformed_model).fullmatch(model):
        return deny(msg.malformed_model)
    if (_rx(pat.frontier_model).search(model)
            and not atype.startswith(tuple(kind(p) for p in rule.claude_frontier_exempt_prefixes)) and not frontier):
        return deny(msg.frontier_reason_required)
    if atype == kind(rule.claude_fork_type) and routine and not frontier:
        return deny(msg.routine_fork)
    if not model:
        if atype in {kind(t) for t in rule.claude_inheriting_types}:
            return deny(msg.explicit_model_required)
        return _ALLOW  # Named tier agents obtain their model from the agent file.
    if not _rx(pat.cheap_model).search(model) and not standard:
        if atype == kind(rule.claude_explore_type) or (atype in {kind(t) for t in rule.claude_general_types}
                                                       and routine):
            return deny(msg.routine_explore)
        if (atype.startswith(kind(rule.claude_lens_prefix)) and routine
                and not _rx(pat.judgment_description).search(description)):
            return deny(msg.routine_lens)
    return _ALLOW


def _fire_log(spec: GuardrailsSpec, decision: GuardrailDecision) -> None:
    try:
        line = (f"{datetime.now(timezone.utc).date().isoformat()} "
                f"{spec.rule_id_map.get(decision.rule, decision.rule)} pitloop-guardrails\n")
        with Path(spec.fire_log_path).expanduser().open("a", encoding="utf-8") as handle:
            handle.write(line)
    except OSError:
        pass  # Logging must never break or slow a guardrail decision.


def evaluate_guardrails(payload: Mapping[str, Any], *, harness: str, cwd: str,
                        spec: GuardrailsSpec, pool_tab: str | None = None, pool_session: str | None = None,
                        pool_panes_fn: Callable[[str | None, str | None], set[str] | None] | None = None,
                        env: Mapping[str, str] | None = None,
                        ) -> GuardrailDecision:
    """Evaluate the rules, then append deny and ask decisions to the optional fire log.

    `env` is the hook process's own launch environment (default os.environ). Role and project
    come only from it and from cwd, never from the tool-call payload.
    """
    decision = _evaluate(payload, harness=harness, cwd=cwd, spec=spec, pool_tab=pool_tab,
                         pool_session=pool_session, pool_panes_fn=pool_panes_fn, env=env)
    if decision.action != "allow" and spec.fire_log_path:
        _fire_log(spec, decision)
    return decision


def _evaluate(payload: Mapping[str, Any], *, harness: str, cwd: str,
              spec: GuardrailsSpec, pool_tab: str | None = None, pool_session: str | None = None,
              pool_panes_fn: Callable[[str | None, str | None], set[str] | None] | None = None,
              env: Mapping[str, str] | None = None,
              ) -> GuardrailDecision:
    """Evaluate enabled secrets, git, role, escalation, pool-pane, and subagent rules."""
    op = normalize_tool_call(payload, harness=harness)
    name, args = op.raw_name, op.raw_args
    base = Path(cwd).expanduser().resolve()
    data = args if isinstance(args, Mapping) else {}
    command = op.command if op.kind == "shell_exec" else ""
    paths = list(op.paths)
    if op.kind == "code_exec":
        pending = _ALLOW
        for nested in op.nested_commands:
            decision = _evaluate({"tool_name": "exec_command", "tool_input": {"cmd": nested}},
                harness="codex", cwd=cwd, spec=spec, pool_tab=pool_tab, pool_session=pool_session,
                pool_panes_fn=pool_panes_fn, env=env)
            if decision.action == "deny":
                return decision
            if decision.action == "ask":
                pending = decision
        secret_vars = any(_SECRET_VAR.search(var) for var in re.findall(r"\b[A-Z][A-Z_0-9]*\b", op.command))
        if spec.secrets_enabled and (any(_env_path(p) for p in op.nested_paths)
                or (secret_vars and ("process.env" in op.command or "$" in op.command))):
            return GuardrailDecision("deny", "secrets", "Wrapped code may expose secret values.")
        if spec.role_boundaries.enabled:
            decision = _role_decision(list(op.nested_paths), base, spec.role_boundaries, env)
            if decision.action != "allow":
                return decision
        if spec.git_enabled and re.search(
                r"\bgit\s+(?:reset\s+[^;\n]*--hard|push\s+[^;\n]*(?:--force\b(?!-with-lease)|-f\b)|"
                r"clean\s+-[fdx]+|checkout\s+--(?:\s|$))", op.command):
            return GuardrailDecision("ask", "git_destructive", "Wrapped code contains destructive git operations.")
        if getattr(spec, "protect_pool_panes", False) and re.search(
                r"\bherdr\b[^;\n]*\bpane\s+close\b", op.command):
            decision = _pool_pane_decision(op.command, pool_tab, pool_session, pool_panes_fn,
                                           _pool_pane_reason(spec))
            if decision.action != "allow":
                return decision
            return GuardrailDecision("deny", "pool_pane", "Cannot safely resolve a wrapped pane close.")
        return pending
    if spec.secrets_enabled:
        if command and _secret_command(str(command), base):
            return GuardrailDecision("deny", "secrets", "This command may expose secret values in the transcript.")
        if op.kind == "file_read" and any(_env_path(p) for p in paths):
            return GuardrailDecision("deny", "secrets", "Reading this file exposes secret values in the transcript.")
    if spec.git_enabled and command:
        decision = _git_decision(str(command), base, spec)
        if decision.action != "allow":
            return decision
    if spec.role_boundaries.enabled and name in _WRITE:
        decision = _role_decision(paths, base, spec.role_boundaries, env)
        if decision.action != "allow":
            return decision
    gate = spec.escalation_gate

    def sender(targets: list[str]) -> tuple[str, bool] | GuardrailDecision:
        """Return (role, master_blocked), or a deny when the launch-env pair conflicts."""
        cwd_role = _sender_role(base, spec.role_boundaries, {})
        try:
            role = _sender_role(base, spec.role_boundaries, env)
        except config.SettingConflictError as exc:
            detected = {"project": "project session", "master": "master session"}.get(
                cwd_role, "no master or project role")
            recipients = ", ".join(targets) or "no recipient"
            return GuardrailDecision("deny", "escalation_gate", _conflict_reason(exc, "escalation gate")
                                     + f" Detected role: {detected} (from cwd). cwd: {base}. "
                                     f"Target: recipient {recipients}.")
        # A launch env can lower master to other, but the master-only recipient block still applies.
        return role, "master" in (role, cwd_role)

    if gate.enabled and name in _MESSAGE:
        recipient = str(next((data[key] for key in ("to", "recipient", "Recipient", "target", "recipient_name")
                              if key in data), ""))
        body = str(next((data[key] for key in ("message", "Message", "content", "body") if key in data), ""))
        found = sender([recipient])
        if isinstance(found, GuardrailDecision):
            return found
        role, master_blocked = found
        if (master_blocked and gate.master_blocked_target_pattern
                and re.search(gate.master_blocked_target_pattern, recipient)):
            return GuardrailDecision("deny", "escalation_gate", "The master role may not message this recipient directly.")
        if any(tag.casefold() in body.casefold() for tag in gate.exempt_tags):
            return _ALLOW
        if role != "master" and gate.target_pattern and re.search(gate.target_pattern, recipient):
            if gate.required_tags and not any(tag.casefold() in body.casefold() for tag in gate.required_tags):
                if gate.inbox_path:
                    return _inbox_notice(gate, spec, base, body, "The message needs a required escalation tag.")
                return GuardrailDecision("deny", "escalation_gate", "The message needs a required escalation tag.")
            if len(body.split()) > gate.max_words:
                return GuardrailDecision("deny", "escalation_gate", "The message exceeds the escalation word limit.")
        if role != "project" and any(re.search(pattern, body) for pattern in gate.block_patterns):
            return GuardrailDecision("deny", "escalation_gate", "The message matches a blocked escalation pattern.")
    if gate.enabled and command and (gate.shell_target_pattern or gate.master_blocked_target_pattern):
        messages = _herdr_messages(str(command))
        found = sender([target for target, _ in messages]) if messages else ("other", False)
        if isinstance(found, GuardrailDecision):
            return found
        role, master_blocked = found
        for target, body in messages:
            if (master_blocked and gate.master_blocked_target_pattern
                    and re.search(gate.master_blocked_target_pattern, target)):
                return GuardrailDecision("deny", "escalation_gate", "The master role may not message this recipient directly.")
            if any(tag.casefold() in body.casefold() for tag in gate.exempt_tags):
                continue
            if role != "master" and gate.shell_target_pattern and re.search(gate.shell_target_pattern, target):
                if gate.required_tags and not any(tag.casefold() in body.casefold() for tag in gate.required_tags):
                    if gate.inbox_path:
                        return _inbox_notice(gate, spec, base, body, "The message needs a required escalation tag.")
                    return GuardrailDecision("deny", "escalation_gate", "The message needs a required escalation tag.")
                if len(body.split()) > gate.max_words:
                    return GuardrailDecision("deny", "escalation_gate", "The message exceeds the escalation word limit.")
            if role != "project" and any(re.search(pattern, body) for pattern in gate.block_patterns):
                return GuardrailDecision("deny", "escalation_gate", "The message matches a blocked escalation pattern.")
    if getattr(spec, "protect_pool_panes", False) is True and command:
        decision = _pool_pane_decision(str(command), pool_tab, pool_session, pool_panes_fn,
                                       _pool_pane_reason(spec))
        if decision.action != "allow":
            return decision
    if getattr(spec, "subagent_tier_enabled", False) is True and name in _SUBAGENT:
        return evaluate_subagent_tier(payload, harness=harness, rules=getattr(spec, "rules", None))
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


def _pool_pane_reason(spec: GuardrailsSpec) -> str:
    rules = getattr(spec, "rules", None)
    return rules.pool_panes.deny_reason if isinstance(rules, GuardrailRulesSpec) else _POOL_PANE_REASON


def evaluate_subagent_tier(payload: Mapping[str, Any], *, harness: str,
                           rules: GuardrailRulesSpec | None = None) -> GuardrailDecision:
    """Evaluate the profile subagent policy; unusable rules deny subagent calls only."""
    op = normalize_tool_call(payload, harness=harness)
    if op.raw_name not in _SUBAGENT:
        return _ALLOW
    tier = rules.subagent_tier if isinstance(rules, GuardrailRulesSpec) else None
    if tier is None:
        reason = (rules.error if isinstance(rules, GuardrailRulesSpec) and rules.error else
                  "No guardrail_rules.toml was loaded beside config.json. Create it, or set "
                  "guardrails.subagent_tier_enabled to false in config.json.")
        return GuardrailDecision("deny", "subagent_tier", "Subagent tier rules are unusable: " + reason)
    return _subagent_tier_decision(op.raw_name, op.raw_args if isinstance(op.raw_args, Mapping) else {}, harness, tier)
