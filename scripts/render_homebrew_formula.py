#!/usr/bin/env python3
"""Render the Pitloop Homebrew formula with a release URL and checksum.

Pure standard library. Rendering is idempotent: the same inputs always
produce the same output.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

DEFAULT_TEMPLATE = Path(__file__).resolve().parent.parent / "packaging" / "homebrew" / "pitloop.rb"
URL_TEMPLATE = "https://github.com/Endlesscrazz/pitloop/archive/refs/tags/v{version}.tar.gz"
SHA_RE = re.compile(r"[0-9a-f]{64}")
VERSION_RE = re.compile(r"\d+(?:\.\d+)*(?:[-.+]?[0-9A-Za-z.]+)?")


def render(text: str, url: str, sha256: str, version: str) -> str:
    text = re.sub(r'^\s*version ".*"\n', "", text, flags=re.M)
    text, n_url = re.subn(
        r'^(\s*)url ".*"$',
        lambda m: f'{m.group(1)}url "{url}"\n{m.group(1)}version "{version}"',
        text, count=1, flags=re.M,
    )
    text, n_sha = re.subn(r'^(\s*)sha256 ".*"$', lambda m: f'{m.group(1)}sha256 "{sha256}"', text, count=1, flags=re.M)
    if n_url != 1 or n_sha != 1:
        raise ValueError("template must contain exactly one url and one sha256 line")
    return text


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--version", required=True, help="release version without the leading v")
    p.add_argument("--url", help="source tarball URL (default: GitHub tag archive for --version)")
    p.add_argument("--sha256", required=True, help="sha256 of the source tarball")
    p.add_argument("--output", required=True, help="path to write the rendered formula")
    p.add_argument("--template", default=str(DEFAULT_TEMPLATE), help="formula template path")
    args = p.parse_args(argv)

    version = args.version.removeprefix("v")
    if not VERSION_RE.fullmatch(version):
        p.error(f"invalid version: {args.version!r}")
    sha = args.sha256.lower()
    if not SHA_RE.fullmatch(sha):
        p.error("--sha256 must be 64 lowercase hex characters")
    url = args.url or URL_TEMPLATE.format(version=version)

    try:
        rendered = render(Path(args.template).read_text(encoding="utf-8"), url, sha, version)
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(rendered, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
