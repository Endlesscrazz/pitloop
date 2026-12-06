"""Pitloop CLI entry point forwarding directly to the unified control plane."""

from __future__ import annotations

from ocx.cli import main

__all__ = ["main"]


if __name__ == "__main__":
    raise SystemExit(main())
