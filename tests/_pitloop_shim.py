"""Resolvable `pitloop` stand-in for tests that reach the launcher resolver.

Why this exists: `ocx.backends.resolve_pitloop_command` refuses a worker launch when no
`pitloop` executable is on PATH (nor next to the interpreter). CI runs the suite with a
minimal PATH and no installed `pitloop`, so every test that builds a real launch plan would
fail before reaching the code it checks. These tests only need the name to resolve.

The shim is a real executable in a temporary directory that is prepended to PATH, so the
real resolver code path (`shutil.which`) stays exercised. Running it fails loudly: no test
that uses it should ever execute it.

Use from a test module:

    from tests._pitloop_shim import install_pitloop_shim_for_module

    def setUpModule() -> None:
        install_pitloop_shim_for_module()
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import tempfile
import unittest
from unittest import mock

SHIM_BODY = """#!/bin/sh
echo "tests/_pitloop_shim.py: this 'pitloop' is a test stub for PATH resolution only; it must not run." >&2
exit 97
"""


def make_pitloop_shim_dir() -> Path:
    """Create a temporary directory holding an executable `pitloop` stub; caller removes it."""
    root = Path(tempfile.mkdtemp(prefix="pitloop-shim-")).resolve()
    shim = root / "pitloop"
    shim.write_text(SHIM_BODY, encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return root


def install_pitloop_shim_for_module() -> Path:
    """Prepend a `pitloop` shim to PATH until the calling test module finishes.

    Call from `setUpModule`. Cleanup (PATH restore and directory removal) is registered with
    `unittest.addModuleCleanup`, so it runs even if a later module fixture fails.
    """
    root = make_pitloop_shim_dir()
    unittest.addModuleCleanup(shutil.rmtree, str(root), ignore_errors=True)
    current = os.environ.get("PATH", "")
    patcher = mock.patch.dict(os.environ, {"PATH": f"{root}{os.pathsep}{current}" if current else str(root)})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)
    return root
