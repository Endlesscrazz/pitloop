"""Compatibility shim: every `ocx.<module>` is the same object as `pitloop.<module>`.

The engine lives in `pitloop`. This package holds no engine code; it only keeps old imports,
`patch("ocx....")` targets, the `ocx`/`ocx2` console scripts and `python -m ocx.<module>` working.
Set PITLOOP_OCX_TRIPWIRE_PATH to a file to log each use of the old name as one JSON line.
"""

from __future__ import annotations

import importlib
import importlib.abc
import importlib.machinery
import importlib.util
import json
import os
import stat
import sys
import time
from types import CodeType, ModuleType
from typing import Any

import pitloop

__path__: list[str] = []  # no files of its own: only the finder below resolves submodules

TRIPWIRE_ENV = "PITLOOP_OCX_TRIPWIRE_PATH"
_PREFIX = "ocx."


def _tripwire(channel: str, target: str) -> None:
    """Append one JSON line for a use of the old name. Never raises and never writes to stdout."""
    try:
        path = os.environ.get(TRIPWIRE_ENV)
        if not path:
            return
        line = json.dumps({"ts": time.time(), "channel": channel, "target": target}) + "\n"
        # O_NONBLOCK: a FIFO without a reader fails here instead of hanging the import.
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NONBLOCK", 0), 0o600)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode):
                return
            try:
                if os.path.samestat(opened, os.fstat(1)):
                    return  # the path names this process's own stdout
            except OSError:
                pass  # stdout is closed
            os.write(fd, line.encode("utf-8"))
        finally:
            os.close(fd)
    except Exception:
        pass


def _run_as_main(fullname: str) -> None:
    """Body of `python -m ocx.<module>`: run the real module as the main program."""
    _tripwire("run", fullname)
    if fullname == "ocx.cli":
        from pitloop.cli import main

        raise SystemExit(main(prog="ocx"))
    import runpy

    runpy.run_module("pitloop." + fullname[len(_PREFIX):], run_name="__main__", alter_sys=False)


class _OcxAliasLoader(importlib.abc.Loader):
    """Hand out the real `pitloop` module under its `ocx` name."""

    def __init__(self) -> None:
        self._identity: dict[str, Any] = {}

    def create_module(self, spec: importlib.machinery.ModuleSpec) -> ModuleType:
        module = importlib.import_module("pitloop." + spec.name[len(_PREFIX):])
        self._identity = {name: getattr(module, name, None) for name in ("__name__", "__package__", "__spec__")}
        return module

    def exec_module(self, module: ModuleType) -> None:
        # The import system has just stamped the alias spec on the shared module. Undo that, or
        # its later relative imports would see __package__ != __spec__.parent.
        for name, value in self._identity.items():
            setattr(module, name, value)
        _tripwire("import", "ocx." + self._identity["__name__"].partition(".")[2])

    def get_code(self, fullname: str) -> CodeType:
        """Code that runpy executes for `python -m ocx.<module>`."""
        source = f"import ocx\nocx._run_as_main({fullname!r})\n"
        return compile(source, f"<{fullname} compatibility shim>", "exec")


class _OcxAliasFinder(importlib.abc.MetaPathFinder):
    """Resolve `ocx.<module>` when, and only when, `pitloop.<module>` exists."""

    def find_spec(self, fullname: str, path: Any = None, target: Any = None) -> importlib.machinery.ModuleSpec | None:
        if not fullname.startswith(_PREFIX) or fullname.endswith(".__main__"):
            return None
        real = importlib.util.find_spec("pitloop." + fullname[len(_PREFIX):])
        if real is None:
            return None
        return importlib.machinery.ModuleSpec(fullname, _OcxAliasLoader(), origin=real.origin)


def _install_finder() -> None:
    """Keep exactly one alias finder, also after `ocx` is re-imported or reloaded."""
    sys.meta_path[:] = [
        finder for finder in sys.meta_path
        if (type(finder).__module__, type(finder).__name__) != (__name__, "_OcxAliasFinder")
    ]
    sys.meta_path.insert(0, _OcxAliasFinder())


def __getattr__(name: str) -> Any:
    if not name.startswith("_"):
        try:
            return importlib.import_module(_PREFIX + name)
        except ModuleNotFoundError as error:
            if error.name != _PREFIX + name:
                raise
    try:
        return getattr(pitloop, name)
    except AttributeError:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from None


def __dir__() -> list[str]:
    return sorted({*globals(), *dir(pitloop), *pitloop.__all__})


_install_finder()
_tripwire("import", "ocx")
