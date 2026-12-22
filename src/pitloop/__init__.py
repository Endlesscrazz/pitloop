"""Pitloop — model-agnostic control plane and portable profile manager for coding agents."""

from __future__ import annotations

from importlib import metadata
from pathlib import Path
from typing import Any

__all__ = ["__version__", "build_identity", "main"]

try:
    __version__ = metadata.version("pitloop")
except metadata.PackageNotFoundError:
    import tomllib

    with (Path(__file__).resolve().parents[2] / "pyproject.toml").open("rb") as source:
        __version__ = tomllib.load(source)["project"]["version"]


def build_identity() -> str:
    """Identify this module, never the project in the caller's working directory."""
    import hashlib
    import json
    import subprocess

    package = Path(__file__).resolve().parent
    root = package.parents[1]
    if package.parent.name == "src" and (root / "pyproject.toml").is_file():
        if not (root / ".git").exists():
            return "development checkout revision unknown"
        try:
            revision = subprocess.check_output(
                ["git", "-C", str(root), "rev-parse", "HEAD"], text=True,
                stderr=subprocess.DEVNULL, timeout=3,
            ).strip()
        except (OSError, subprocess.SubprocessError):
            revision = "unknown"
        return f"development checkout {revision}"

    stamp = package / "_revision.txt"
    if stamp.is_file():
        return f"wheel revision {stamp.read_text().strip()}"
    dist = metadata.distribution("pitloop")
    direct = dist.read_text("direct_url.json")
    if direct:
        vcs = json.loads(direct).get("vcs_info", {})
        if vcs.get("commit_id"):
            ref = vcs.get("requested_revision", "")
            kind = "release ref" if ref == f"v{__version__}" else "development ref"
            return f"{kind} {ref or 'HEAD'} {vcs['commit_id']}"
    record = dist.read_text("RECORD")
    if record:
        return f"installed RECORD sha256={hashlib.sha256(record.encode()).hexdigest()}"
    return "installed revision unknown"


def __getattr__(name: str) -> Any:
    """Load the CLI only when `main` is asked for, so importing the package stays cheap."""
    if name == "main":
        from .cli import main

        return main
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
