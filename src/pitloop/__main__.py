"""Allow running Pitloop via `python -m pitloop`."""

from __future__ import annotations

from .cli import main

raise SystemExit(main())
