#!/usr/bin/env python3
"""Local commit-message and file hygiene check driven by a private blocklist file.

The script holds no word lists. It reads a JSON blocklist from a local config path and
refuses text that matches it. With no config file present it passes everything.

Use it as a git `commit-msg` hook (never edits the message file):

    commit_msg_hygiene.py [--config PATH] <commit_msg_file>

Or scan files:

    commit_msg_hygiene.py --scan [--repo-root DIR] [--config PATH] <file> [<file> ...]

Config resolution, first match wins: `--config`, the `PITLOOP_HYGIENE_CONFIG` environment
variable, then `~/.config/pitloop/hygiene-blocklist.json`. Allowed keys: `blocked_words`
(case-insensitive, whole-token match), `blocked_regexes` (searched per line) and
`exempt_paths` (repo-relative files that `--scan` skips). An invalid config fails closed.
Output never repeats a blocked word; hits show the file, line, rule kind and rule index only.

Pure standard library. It does not import anything from the Pitloop package.
"""

import argparse
import json
import os
import re
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Mapping, Sequence

if sys.version_info < (3, 11):
    sys.exit("hygiene: Python 3.11 or newer is required")

CONFIG_ENV_VAR = "PITLOOP_HYGIENE_CONFIG"
ALLOWED_KEYS = frozenset({"blocked_words", "blocked_regexes", "exempt_paths"})
SCISSORS_RE = re.compile(r"^# -+ >8 -+\s*$")


@dataclass(frozen=True)
class HygieneConfig:
    blocked_words: tuple[str, ...] = ()
    blocked_regexes: tuple[str, ...] = ()
    exempt_paths: tuple[str, ...] = ()


@dataclass(frozen=True)
class HygieneHit:
    path: str | None
    line_number: int
    rule_kind: str  # "blocked_word" or "blocked_regex"
    rule_index: int


def _normalize_rel(path_text: str) -> str:
    text = path_text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text


def resolve_config_path(config_path: str | os.PathLike[str] | None = None,
                        env: Mapping[str, str] | None = None) -> Path:
    """Explicit path, then PITLOOP_HYGIENE_CONFIG, then the default under the home directory."""
    if config_path is not None:
        if not os.fspath(config_path).strip():
            raise ValueError("explicit config path must not be empty or whitespace")
        return Path(config_path)
    environment = os.environ if env is None else env
    from_env = (environment.get(CONFIG_ENV_VAR) or "").strip()
    if from_env:
        return Path(from_env)
    home_text = (environment.get("HOME") or "").strip() if env is not None else ""
    home = Path(home_text) if home_text else Path.home()
    return home / ".config" / "pitloop" / "hygiene-blocklist.json"


def _string_list(data: dict, key: str) -> tuple[str, ...]:
    if key not in data:
        return ()
    value = data[key]
    if not isinstance(value, list):
        raise ValueError(f"{key} must be a list")
    for index, entry in enumerate(value):
        if not isinstance(entry, str):
            raise ValueError(f"{key}[{index}] must be a string")
        if not entry.strip():
            raise ValueError(f"{key}[{index}] must not be empty or whitespace")
    return tuple(value)


def load_hygiene_config(config_path: str | os.PathLike[str] | None = None,
                        env: Mapping[str, str] | None = None) -> HygieneConfig | None:
    """Load the blocklist. Returns None when the file is absent; raises ValueError when invalid."""
    path = resolve_config_path(config_path, env)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"cannot inspect hygiene config: {exc.strerror or 'access error'}") from None
    if stat.S_ISLNK(info.st_mode):
        try:
            info = os.stat(path)
        except FileNotFoundError:
            raise ValueError("hygiene config is a broken symbolic link") from None
        except OSError as exc:
            raise ValueError(f"cannot inspect hygiene config: {exc.strerror or 'access error'}") from None
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("hygiene config is not a regular file")
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ValueError(f"cannot read hygiene config: {exc.strerror or 'access error'}") from None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("hygiene config is not valid UTF-8") from None
    try:
        data = json.loads(text)
    except ValueError:
        raise ValueError("hygiene config is not valid JSON") from None
    if not isinstance(data, dict):
        raise ValueError("hygiene config must be a JSON object")
    if any(key not in ALLOWED_KEYS for key in data):
        raise ValueError("hygiene config has unknown top-level key(s)")
    words = _string_list(data, "blocked_words")
    regexes = _string_list(data, "blocked_regexes")
    exempt = _string_list(data, "exempt_paths")
    for index, pattern in enumerate(regexes):
        try:
            re.compile(pattern)
        except re.error:
            raise ValueError(f"blocked_regexes[{index}] is not a valid regex") from None
    return HygieneConfig(words, regexes, tuple(_normalize_rel(entry.strip()) for entry in exempt))


def _word_pattern(word: str) -> re.Pattern[str]:
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(word)}(?![A-Za-z0-9])", re.IGNORECASE)


def _scan_pairs(pairs: Iterable[tuple[int, str]], config: HygieneConfig,
                path: str | None) -> list[HygieneHit]:
    words = [_word_pattern(word) for word in config.blocked_words]
    regexes = [re.compile(pattern) for pattern in config.blocked_regexes]
    hits: list[HygieneHit] = []
    for line_number, line in pairs:
        for index, pattern in enumerate(words):
            if pattern.search(line):
                hits.append(HygieneHit(path, line_number, "blocked_word", index))
        for index, pattern in enumerate(regexes):
            if pattern.search(line):
                hits.append(HygieneHit(path, line_number, "blocked_regex", index))
    return hits


def scan_text(text: str, config: HygieneConfig | None, *, path: str | None = None) -> list[HygieneHit]:
    if config is None:
        return []
    return _scan_pairs(enumerate(text.splitlines(), start=1), config, path)


def _relative_path(path: Path, repo_root: Path | None) -> str:
    if repo_root is not None:
        try:
            return _normalize_rel(path.resolve().relative_to(repo_root.resolve()).as_posix())
        except (ValueError, OSError):
            pass
    return _normalize_rel(path.as_posix())


def scan_files(paths: Iterable[Path], config: HygieneConfig | None, *,
               repo_root: Path | None = None) -> list[HygieneHit]:
    if config is None:
        return []
    exempt = set(config.exempt_paths)
    hits: list[HygieneHit] = []
    for raw_path in paths:
        path = Path(raw_path)
        relative = _relative_path(path, repo_root)
        if relative in exempt:
            continue
        data = path.read_bytes()
        if b"\x00" in data:
            continue  # binary file
        text = data.decode("utf-8", errors="replace")
        hits.extend(scan_text(text, config, path=relative))
    return hits


def strip_commit_comments_and_scissors(message: str) -> list[tuple[int, str]]:
    """Keep (1-based line number, line) pairs git would keep: stop at a scissors line, drop # comments."""
    kept: list[tuple[int, str]] = []
    for line_number, line in enumerate(message.splitlines(), start=1):
        if SCISSORS_RE.match(line):
            break
        if line.startswith("#"):
            continue
        kept.append((line_number, line))
    return kept


def check_commit_message(message: str, config: HygieneConfig | None) -> list[HygieneHit]:
    if config is None:
        return []
    return _scan_pairs(strip_commit_comments_and_scissors(message), config, None)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="commit_msg_hygiene.py",
        description="Check a commit message (hook mode) or files (--scan) against a local blocklist.",
    )
    parser.add_argument("--config", help="blocklist JSON path (default: env var, then the home config)")
    parser.add_argument("--scan", action="store_true", help="scan the given files instead of a commit message")
    parser.add_argument("--repo-root", help="with --scan: make file paths repo-relative for exempt_paths")
    parser.add_argument("targets", nargs="+", metavar="FILE", help="commit message file, or files for --scan")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if not args.scan and len(args.targets) != 1:
        parser.error("hook mode takes exactly one commit message file")
    if args.repo_root and not args.scan:
        parser.error("--repo-root is only valid with --scan")
    try:
        config = load_hygiene_config(args.config)
    except ValueError as exc:
        print(f"hygiene: config error: {exc}", file=sys.stderr)
        return 1
    if config is None:
        return 0
    try:
        if args.scan:
            repo_root = Path(args.repo_root) if args.repo_root else None
            hits = scan_files([Path(target) for target in args.targets], config, repo_root=repo_root)
        else:
            message = Path(args.targets[0]).read_bytes().decode("utf-8", errors="replace")
            hits = check_commit_message(message, config)
            hits = [HygieneHit("commit message", hit.line_number, hit.rule_kind, hit.rule_index) for hit in hits]
    except OSError as exc:
        print(f"hygiene: cannot read input: {exc.strerror or exc}", file=sys.stderr)
        return 1
    for hit in hits:
        print(f"{hit.path}:{hit.line_number}: {hit.rule_kind}[{hit.rule_index}]", file=sys.stderr)
    if hits:
        print(f"hygiene: {len(hits)} blocked match(es); rewrite in plain English and retry", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
