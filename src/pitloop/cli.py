"""Pitloop CLI entry point forwarding directly to the unified control plane."""

from __future__ import annotations

from ocx.cli import main as _ocx_main

__all__ = ["main"]


def main(argv: list[str] | None = None) -> int:
    """Run one Pitloop CLI command with pitloop branding and 8-verb help."""
    return _ocx_main(argv, prog="pitloop")


if __name__ == "__main__":
    raise SystemExit(main())
