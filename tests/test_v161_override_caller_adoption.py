"""v1.6.1 Packet 1b: every CLI and MCP entry point adopts the Packet 1a override resolver.

Entry points covered (real code paths, no patched parser, no dry-run-only proof): `cut`, `run`
(direct and `--pool`), `review`, `route`, `status`, `use --status`, `list`, `pitloop_dispatch`
(`launch=true`), `pitloop_gate` and `pitloop_status`. Each runs against pinned, sibling, custom, and
bundled multi-provider harnesses so the explicit registry snapshot is proven end to end.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from ocx import cli, mcp_server
from ocx.active_override import ActiveOverride, save_active_override
from ocx.backends import InPlaceBackend
from ocx.config import load_config
from ocx.adapters import get_adapter
from ocx.harnesses import build_registry, model_compatible_with_harness, resolve_model_for_harness, resolve_profile_model
from ocx.routing_policy import pair_opposite_critic
from ocx.schema import BackendHandle, CriticReport
from tests._pitloop_shim import install_pitloop_shim_for_module
from tests.test_critic import response_payload
from tests.test_mcp_server import McpTestCase
from tests.test_phase3_cli import _git, _make_repo

APPROVE = json.dumps(response_payload(reviewed_files=["src/app.py"]))
BAD_STATES = ("expired", "corrupt", "unreadable")


def setUpModule() -> None:
    install_pitloop_shim_for_module()


@dataclass(frozen=True)
class Kind:
    """One harness kind with the models the request shapes need."""

    label: str
    harness: str
    model: str  # the override model
    other: str  # a different model that is compatible with the harness
    foreign: str  # a model of another vendor
    foreign_accepted: bool  # multi-provider harnesses accept any model
    conflict: str  # a different harness an explicit flag may name
    author: str  # the task author: an opposite vendor, so strict review accepts the harness


KINDS = (
    Kind("pinned-claude", "claude", "claude-sonnet-5-5", "claude-opus-5-5", "gpt-6.1-sol", False, "codex", "codex"),
    Kind("pinned-codex", "codex", "gpt-6.1-sol", "gpt-6.2-astra", "claude-opus-5-5", False, "claude", "claude"),
    Kind("sibling-gemini", "gemini", "gemini-4-hydrogen-high", "gemini-4-hydrogen-low", "gpt-6.1-sol", False, "claude", "claude"),
    Kind("sibling-agy", "agy", "gemini-4-hydrogen-high", "gemini-4-hydrogen-low", "gpt-6.1-sol", False, "claude", "claude"),
    Kind("custom", "mycustom", "mycustom-1", "mycustom-2", "gpt-6.1-sol", False, "claude", "claude"),
    Kind("multi-provider", "aider", "gemini-4-hydrogen-high", "gemini-4-hydrogen-low", "gpt-6.1-sol", True, "claude", "claude"),
)


@dataclass(frozen=True)
class Shape:
    """One RCA 3A request shape: what the caller names explicitly."""

    name: str
    harness: str  # "none", "match" (the override harness), or "conflict" (another harness)
    model: str  # "none", "compatible", or "foreign"


SHAPES = (
    Shape("override-only", "none", "none"),
    Shape("matching-harness", "match", "none"),
    Shape("matching-harness-compatible-model", "match", "compatible"),
    Shape("compatible-model-only", "none", "compatible"),
    Shape("conflicting-harness", "conflict", "none"),
    Shape("matching-harness-foreign-model", "match", "foreign"),
)


def expected_model(kind: Kind, shape: Shape) -> str:
    """The override harness always wins; a compatible requested model is kept, a foreign one is not."""
    if shape.model == "compatible":
        return kind.other
    if shape.model == "foreign" and kind.foreign_accepted:
        return kind.foreign
    return kind.model


def request_flags(kind: Kind, shape: Shape, role_flag: str) -> list[str]:
    flags: list[str] = []
    if shape.harness == "match":
        flags += [role_flag, kind.harness]
    elif shape.harness == "conflict":
        flags += [role_flag, kind.conflict]
    if shape.model == "compatible":
        flags += ["--model", kind.other]
    elif shape.model == "foreign":
        flags += ["--model", kind.foreign]
    return flags


def request_args(kind: Kind, shape: Shape) -> dict[str, str]:
    args: dict[str, str] = {}
    if shape.harness == "match":
        args["executor"] = kind.harness
    elif shape.harness == "conflict":
        args["executor"] = kind.conflict
    if shape.model == "compatible":
        args["model"] = kind.other
    elif shape.model == "foreign":
        args["model"] = kind.foreign
    return args


def override_for(kind: Kind, *, executor: bool = True, reviewer: bool = True) -> ActiveOverride:
    return ActiveOverride(
        executor=kind.harness if executor else None, executor_model=kind.model if executor else None,
        reviewer=kind.harness if reviewer else None, reviewer_model=kind.model if reviewer else None,
        updated_at=datetime.now(timezone.utc).isoformat(),
    )


def write_bad_override(path: Path, state: str) -> None:
    """Make the override file corrupt, expired, or unreadable (a directory fails on every platform)."""
    if path.is_dir():
        path.rmdir()
    path.unlink(missing_ok=True)
    if state == "corrupt":
        path.write_text("{not json", encoding="utf-8")
    elif state == "expired":
        past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        path.write_text(json.dumps({
            "executor": "codex", "executor_model": "gpt-6.1-sol", "reviewer": "codex",
            "reviewer_model": "gpt-6.1-sol", "expires_at": past,
        }), encoding="utf-8")
    elif state == "unreadable":
        path.mkdir()  # reading a directory raises IsADirectoryError (OSError) on every platform
    else:  # pragma: no cover
        raise AssertionError(state)


class CapturingInPlace(InPlaceBackend):
    """The real in-place backend class with the process start replaced by a recorder."""

    plans: list = []

    def __init__(self, *_args, **_kwargs) -> None:
        super().__init__(isatty=lambda: True, env={})

    def launch(self, plan, *, task_id, wait=True, on_launch=None):
        type(self).plans.append(plan)
        if on_launch is not None:
            on_launch(None)
        return BackendHandle(backend="inplace", exit_code=0)


class CapturingPool:
    """Stands in for the herdr pane pool only: records the plan and the child argv it would type."""

    plans: list = []
    argvs: list = []

    def __init__(self, **kwargs) -> None:
        self.builder = kwargs["ocx_argv_builder"]

    def launch(self, plan, **_kwargs):
        type(self).plans.append(plan)
        type(self).argvs.append(self.builder("p-9"))
        return BackendHandle(backend="pool", pane_id="p-9")


HARNESS_CONFIG = {
    "harnesses": {
        "mycustom": {
            "family": "mycustom-labs", "executable": sys.executable, "default_model": "mycustom-1",
            "model_provider": "google", "argv_template": ["-B", "-c", "pass"],
            "critic_argv_template": ["-B", "-c", "pass"],
            "profile_models": {"cheap": "mycustom-1", "standard": "mycustom-1", "frontier": "mycustom-2"},
        },
        "aider": {"bundled": True},
    },
}


def scrub_ambient_env(root: Path, config: Path) -> None:
    """Drop every ambient PITLOOP_/OCX_/HERDR_ setting, then pin the hermetic ones this suite needs."""
    for name in list(os.environ):
        if name.startswith(("PITLOOP_", "OCX_", "HERDR_")):
            del os.environ[name]
    home = root / "home"
    home.mkdir(exist_ok=True)
    bindir = root / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "aider"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    models = root / "models.toml"
    models.write_text("", encoding="utf-8")
    os.environ.update({
        "HOME": str(home), "CODEX_HOME": str(home / ".codex"),
        "XDG_CONFIG_HOME": str(root / "xdg"), "XDG_DATA_HOME": str(root / "xdg-data"),
        "OCX_MODELS_PATH": str(models), "OCX_CONFIG_PATH": str(config),
        "OCX_ACTIVE_OVERRIDE_PATH": str(root / "active-override.json"),
        "OCX_DISABLE_PLANNER_NOTIFY": "1", "PITLOOP_PROFILES_PATH": str(root / "no-profiles.toml"),
        "PATH": str(bindir) + os.pathsep + os.environ.get("PATH", ""),
    })


class CliAdoptionCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps(HARNESS_CONFIG), encoding="utf-8")
        scrub_ambient_env(self.root, self.config)
        self.override_path = Path(os.environ["OCX_ACTIVE_OVERRIDE_PATH"])
        self.repo = _make_repo(self.root)
        self.db = self.root / "ocx.db"
        self.state = self.root / "state.json"
        self.base = ["--db", str(self.db), "--state-out", str(self.state)]
        self.cfg = load_config(self.config)

    # ---- plumbing
    def cli(self, *argv: str) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main([*self.base, *argv])
        return code, stdout.getvalue(), stderr.getvalue()

    def rows(self, sql: str, params: tuple = ()) -> list[tuple]:
        with contextlib.closing(sqlite3.connect(self.db)) as conn:
            return conn.execute(sql, params).fetchall()

    def events(self, task_id: str) -> list[str]:
        return [r[0] for r in self.rows("SELECT source FROM task_events WHERE task_id = ? ORDER BY event_id", (task_id,))]

    def set_override(self, override: ActiveOverride) -> None:
        if self.override_path.is_dir():
            self.override_path.rmdir()
        save_active_override(override)

    def clear_override(self) -> None:
        if self.override_path.is_dir():
            self.override_path.rmdir()
        self.override_path.unlink(missing_ok=True)

    def cut(self, task_id: str, *extra: str, expect: int = 0) -> tuple[dict, str]:
        code, out, err = self.cli(
            "cut", task_id, "--repo", str(self.repo), "--goal", "Refactor", "--base", "main",
            "--tier", "2", "--json", *extra,
        )
        self.assertEqual(code, expect, err)
        return (json.loads(out) if out.strip() else {}), err

    def contract(self, data: dict) -> dict:
        return json.loads(Path(data["contract_path"]).read_text(encoding="utf-8"))

    def db_task(self, task_id: str) -> tuple:
        rows = self.rows("SELECT executor, model FROM tasks WHERE task_id = ?", (task_id,))
        self.assertEqual(len(rows), 1, rows)
        return rows[0]

    def run_real(self, task_id: str, *extra: str, pool: bool = False) -> tuple[int, dict, str, list, list]:
        """A real (non-dry-run) `run`: only the process or pane start is replaced by a recorder."""
        CapturingInPlace.plans, CapturingPool.plans, CapturingPool.argvs = [], [], []
        mode = ["--pool"] if pool else ["--backend", "inplace"]
        with mock.patch.object(cli, "InPlaceBackend", CapturingInPlace), \
                mock.patch.object(cli, "ExecutorPoolBackend", CapturingPool), \
                mock.patch.object(cli, "resolve_pool_session", return_value=""), \
                mock.patch.object(cli, "resolve_pool_tab", return_value=""):
            code, out, err = self.cli("run", task_id, *mode, "--json", *extra)
        plans = CapturingPool.plans if pool else CapturingInPlace.plans
        data = json.loads(out.strip().splitlines()[-1]) if out.strip() else {}
        return code, data, err, plans, list(CapturingPool.argvs)

    def verified_task(self, task_id: str, author: str) -> None:
        self.clear_override()  # the author is cut before any override applies
        data, _ = self.cut(task_id, "--executor", author)
        wt = Path(data["task"]["worktree"])
        (wt / "src" / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
        _git(wt, "add", "src/app.py")
        _git(wt, "commit", "-m", "refactor")
        code, _, err = self.cli("verify", task_id)
        self.assertEqual(code, 0, err)

    def review_real(self, task_id: str, *extra: str) -> tuple[int, dict, str, list[list[str]]]:
        """A real `review`: only the critic subprocess is faked; git runs for real."""
        real_run = subprocess.run
        critic_commands: list[list[str]] = []

        def fake_run(command, *args, **kwargs):
            if command and command[0] == "git":
                return real_run(command, *args, **kwargs)
            critic_commands.append(list(command))
            return subprocess.CompletedProcess(command, 0, APPROVE, "")

        with mock.patch("ocx.critic.subprocess.run", side_effect=fake_run):
            code, out, err = self.cli("review", task_id, "--json", *extra)
        return code, (json.loads(out) if out.strip() else {}), err, critic_commands

    def seed_empty_state(self) -> None:
        self.state.write_text(json.dumps({"tasks": [], "goals": []}), encoding="utf-8")


class CutAdoptionTests(CliAdoptionCase):
    def test_cut_all_request_shapes_all_harness_kinds(self) -> None:
        for kind in KINDS:
            for shape in SHAPES:
                with self.subTest(kind=kind.label, shape=shape.name):
                    self.set_override(override_for(kind))
                    task_id = f"cut-{kind.label}-{shape.name}"
                    data, _ = self.cut(task_id, *request_flags(kind, shape, "--executor"))
                    want = (kind.harness, resolve_model_for_harness(kind.harness, expected_model(kind, shape), custom=self.cfg.harnesses))
                    self.assertEqual((data["task"]["executor"], data["task"]["model"]), want)
                    contract = self.contract(data)
                    self.assertEqual((contract["executor"], contract["model"]), want)
                    self.assertEqual(self.db_task(task_id), want)

    def test_no_override_keeps_v160_behavior(self) -> None:
        explicit, _ = self.cut("plain-explicit", "--executor", "codex", "--model", "gpt-6.2-astra")
        self.assertEqual((explicit["task"]["executor"], explicit["task"]["model"]), ("codex", "gpt-6.2-astra"))
        by_model, _ = self.cut("plain-model", "--model", "claude-opus-5-5")
        self.assertEqual(by_model["task"]["executor"], "claude")
        routed, _ = self.cut("plain-auto")
        self.assertTrue(routed["task"]["executor"])
        self.assertNotIn("override_status", routed)
        self.assertNotIn("override_problem", routed)
        self.assertEqual([e for e in self.events("plain-explicit") if "override" in e], [])

    def test_cut_ignore_override_records_audit_event(self) -> None:
        self.set_override(override_for(KINDS[1]))
        forced, err = self.cut("audit-forced", "--executor", "claude")
        self.assertEqual(forced["task"]["executor"], "codex")
        self.assertIn("pass --ignore-override to bypass", err)
        self.assertNotIn("cut:ignore-override", self.events("audit-forced"))
        bypass, _ = self.cut("audit-bypass", "--executor", "claude", "--ignore-override")
        self.assertEqual(bypass["task"]["executor"], "claude")
        self.assertEqual(self.events("audit-bypass").count("cut:ignore-override"), 1)

    def test_cut_ignore_override_without_a_valid_override_records_nothing(self) -> None:
        self.cut("audit-none", "--executor", "claude", "--ignore-override")
        self.assertNotIn("cut:ignore-override", self.events("audit-none"))
        write_bad_override(self.override_path, "corrupt")
        data, err = self.cut("audit-bad", "--executor", "claude", "--ignore-override")
        self.assertNotIn("cut:ignore-override", self.events("audit-bad"))
        self.assertEqual(err, "")  # an ignored bad file is not reported
        self.assertNotIn("override_problem", data)

    def test_cut_without_executor_adopts_override_harness_and_model(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind.label):
                self.set_override(override_for(kind, reviewer=False))
                data, _ = self.cut(f"only-exec-{kind.label}")
                self.assertEqual(data["task"]["executor"], kind.harness)


class RunAdoptionTests(CliAdoptionCase):
    def prepared(self, kind: Kind, shape: Shape, tag: str) -> str:
        task_id = f"{tag}-{kind.label}-{shape.name}"
        self.clear_override()
        self.cut(task_id, "--executor", kind.author)
        self.set_override(override_for(kind))
        return task_id

    def test_run_direct_all_request_shapes_all_harness_kinds(self) -> None:
        for kind in KINDS:
            for shape in SHAPES:
                with self.subTest(kind=kind.label, shape=shape.name):
                    task_id = self.prepared(kind, shape, "run")
                    code, data, err, plans, _ = self.run_real(task_id, *request_flags(kind, shape, "--executor"))
                    self.assertEqual(code, 0, err)
                    self.assertEqual(len(plans), 1)
                    self.assertEqual((plans[0].executor, plans[0].model), (kind.harness, expected_model(kind, shape)))
                    self.assertEqual(self.db_task(task_id)[0], kind.harness)

    def test_run_pool_all_request_shapes_all_harness_kinds(self) -> None:
        for kind in KINDS:
            for shape in SHAPES:
                with self.subTest(kind=kind.label, shape=shape.name):
                    task_id = self.prepared(kind, shape, "pool")
                    code, data, err, plans, argvs = self.run_real(task_id, *request_flags(kind, shape, "--executor"), pool=True)
                    self.assertEqual(code, 0, err)
                    self.assertEqual((plans[0].executor, plans[0].model), (kind.harness, expected_model(kind, shape)))
                    child = argvs[0]
                    self.assertEqual(child[child.index("--executor") + 1], kind.harness)
                    self.assertEqual(child[child.index("--model") + 1], expected_model(kind, shape))
                    self.assertIn("--model-resolved", child)
                    self.assertNotIn("--ignore-override", child)

    def test_run_pool_forwards_ignore_override_and_records_one_audit_row(self) -> None:
        kind = KINDS[1]
        self.cut("pool-ignore", "--executor", "claude")
        self.set_override(override_for(kind))
        code, data, err, plans, argvs = self.run_real("pool-ignore", "--executor", "claude", "--ignore-override", pool=True)
        self.assertEqual(code, 0, err)
        self.assertEqual((plans[0].executor), "claude")
        child = argvs[0]
        self.assertIn("--ignore-override", child)
        self.assertEqual(child[child.index("--executor") + 1], "claude")
        self.assertEqual(self.events("pool-ignore").count("run:ignore-override"), 1)

    def test_run_direct_ignore_override_records_audit_event(self) -> None:
        self.cut("run-audit", "--executor", "claude")
        self.set_override(override_for(KINDS[1]))
        code, data, err, plans, _ = self.run_real("run-audit", "--executor", "claude", "--ignore-override")
        self.assertEqual(code, 0, err)
        self.assertEqual(plans[0].executor, "claude")
        self.assertEqual(self.events("run-audit").count("run:ignore-override"), 1)

    def test_run_dry_run_records_no_audit_event(self) -> None:
        self.cut("run-dry", "--executor", "claude")
        self.set_override(override_for(KINDS[1]))
        code, out, err = self.cli("run", "run-dry", "--dry-run", "--json", "--executor", "claude", "--ignore-override")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)["executor"], "claude")
        self.assertNotIn("run:ignore-override", self.events("run-dry"))

    def test_run_nested_pool_child_does_not_repeat_the_audit_row(self) -> None:
        self.cut("nested", "--executor", "claude")
        self.set_override(override_for(KINDS[1]))
        code, data, err, plans, argvs = self.run_real("nested", "--executor", "claude", "--ignore-override", pool=True)
        self.assertEqual(code, 0, err)
        child = argvs[0]
        CapturingInPlace.plans = []
        with mock.patch.object(cli, "InPlaceBackend", CapturingInPlace):
            stdout, stderr = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = cli.main(list(child[child.index("--db") - 0:]))
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertEqual(CapturingInPlace.plans[0].executor, "claude")
        self.assertEqual(self.events("nested").count("run:ignore-override"), 1)

    def test_run_stored_model_is_not_leaked_across_an_override_switch(self) -> None:
        self.cut("stored", "--executor", "claude", "--model", "claude-opus-5-5")
        self.set_override(ActiveOverride(executor="codex", reviewer="codex", updated_at="x"))
        code, data, err, plans, _ = self.run_real("stored")
        self.assertEqual(code, 0, err)
        self.assertEqual(plans[0].executor, "codex")
        self.assertNotIn("claude", plans[0].model)

    def test_run_explicit_auto_reroutes_instead_of_keeping_the_stored_executor(self) -> None:
        self.config.write_text(json.dumps({**HARNESS_CONFIG, "defaults": {"executor": "mycustom"}}), encoding="utf-8")
        self.cut("run-auto", "--executor", "claude")
        code, data, err, plans, _ = self.run_real("run-auto", "--executor", "auto")
        self.assertEqual(code, 0, err)
        self.assertEqual(plans[0].executor, "mycustom")
        # With a valid executor override, "auto" is unspecified and the override governs.
        self.cut("run-auto-override", "--executor", "claude")
        self.set_override(override_for(KINDS[1]))
        code, data, err, plans, _ = self.run_real("run-auto-override", "--executor", "auto")
        self.assertEqual((plans[0].executor, plans[0].model), ("codex", "gpt-6.1-sol"))

    def _exec_only(self, harness: str, model: str | None = None) -> ActiveOverride:
        return ActiveOverride(
            executor=harness, executor_model=model, updated_at=datetime.now(timezone.utc).isoformat(),
        )

    def test_r2_b1_explicit_auto_override_switch_never_leaks_foreign_stored_model(self) -> None:
        for pool in (False, True):
            with self.subTest(pool=pool):
                task_id = f"auto-switch-{'pool' if pool else 'direct'}"
                self.clear_override()
                self.cut(task_id, "--executor", "claude", "--model", "claude-opus-5-5")
                self.set_override(self._exec_only("codex"))
                code, data, err, plans, argvs = self.run_real(task_id, "--executor", "auto", pool=pool)
                self.assertEqual(code, 0, err)
                if pool:
                    child = argvs[0]
                    self.assertEqual(child[child.index("--executor") + 1], "codex")
                    self.assertNotIn("claude-opus-5-5", child)
                else:
                    self.assertEqual(plans[0].executor, "codex")
                    self.assertNotEqual(plans[0].model, "claude-opus-5-5")
                    self.assertNotIn("claude", plans[0].model)

    def test_r2_b2_enforced_override_model_beats_profile_even_when_equal_to_stored(self) -> None:
        self.clear_override()
        self.cut("prov-1", "--executor", "claude", "--model", "claude-opus-5-5")
        self.set_override(self._exec_only("claude", "claude-opus-5-5"))
        for flags in (("--executor", "codex", "--profile", "cheap"), ("--profile", "cheap")):
            with self.subTest(flags=flags):
                code, data, err, plans, _ = self.run_real("prov-1", *flags)
                self.assertEqual(code, 0, err)
                self.assertEqual((plans[0].executor, plans[0].model), ("claude", "claude-opus-5-5"))
        # No override: --profile still beats the stored model (v1.6.0).
        self.clear_override()
        code, data, err, plans, _ = self.run_real("prov-1", "--profile", "cheap")
        self.assertEqual(code, 0, err)
        self.assertEqual((plans[0].executor, plans[0].model), ("claude", "claude-haiku-5-5"))

    def test_cut_profile_never_beats_override_model(self) -> None:
        self.set_override(self._exec_only("claude", "claude-opus-5-5"))
        for flags in (("--profile", "cheap"), ("--executor", "codex", "--profile", "cheap")):
            with self.subTest(flags=flags):
                data, _ = self.cut(f"cutprof-{len(flags)}", *flags)
                self.assertEqual((data["task"]["executor"], data["task"]["model"]), ("claude", "claude-opus-5-5"))

    def test_cut_profile_applies_when_override_has_no_model(self) -> None:
        self.set_override(self._exec_only("claude"))
        for flags in (("--profile", "cheap"), ("--executor", "codex", "--profile", "cheap")):
            with self.subTest(flags=flags):
                data, _ = self.cut(f"cutprof-nomodel-{len(flags)}", *flags)
                self.assertEqual((data["task"]["executor"], data["task"]["model"]), ("claude", "claude-haiku-5-5"))

    def test_run_no_override_keeps_v160_behavior(self) -> None:
        self.cut("run-plain", "--executor", "claude", "--model", "claude-opus-5-5")
        code, data, err, plans, _ = self.run_real("run-plain")
        self.assertEqual(code, 0, err)
        self.assertEqual((plans[0].executor, plans[0].model), ("claude", "claude-opus-5-5"))
        self.assertNotIn("override_status", data)
        self.assertNotIn("active_override", data)
        self.cut("run-flag", "--executor", "claude")
        code, data, err, plans, _ = self.run_real("run-flag", "--executor", "codex", "--model", "gpt-6.2-astra")
        self.assertEqual((plans[0].executor, plans[0].model), ("codex", "gpt-6.2-astra"))


class ReviewAdoptionTests(CliAdoptionCase):
    def test_review_all_request_shapes_all_harness_kinds(self) -> None:
        for kind in KINDS:
            for shape in SHAPES:
                with self.subTest(kind=kind.label, shape=shape.name):
                    task_id = f"rev-{kind.label}-{shape.name}"
                    self.verified_task(task_id, kind.author)
                    self.set_override(override_for(kind))
                    code, data, err, commands = self.review_real(task_id, *request_flags(kind, shape, "--reviewer"))
                    self.assertEqual(code, 0, (data, err))
                    self.assertEqual(data["report"]["reviewer"], kind.harness)
                    self.assertEqual(data["report"]["reviewer_requested_model"], expected_model(kind, shape))
                    self.assertEqual(len(commands), 1)

    def test_review_enforce_opposite_vendor_fails_closed_on_same_vendor_override(self) -> None:
        self.verified_task("fc-cli", "claude")
        self.set_override(override_for(KINDS[0]))  # the override forces a claude reviewer for a claude author
        code, data, err, commands = self.review_real("fc-cli", "--enforce-opposite-vendor")
        self.assertNotEqual(code, 0)
        self.assertEqual(commands, [])
        self.assertEqual(self.db_task("fc-cli")[0], "claude")
        self.assertIn("same-vendor critic refused", data["report"]["summary"])
        self.assertEqual(data["report"]["reviewer"], "claude")
        # An explicit different reviewer cannot sidestep the forced override either.
        code, data, err, commands = self.review_real("fc-cli", "--enforce-opposite-vendor", "--reviewer", "codex")
        self.assertNotEqual(code, 0)
        self.assertEqual(commands, [])

    def test_review_ignore_override_lets_the_explicit_reviewer_run(self) -> None:
        self.verified_task("rev-ignore", "claude")
        self.set_override(override_for(KINDS[0]))
        code, data, err, commands = self.review_real("rev-ignore", "--reviewer", "codex", "--ignore-override")
        self.assertEqual(code, 0, (data, err))
        self.assertEqual(data["report"]["reviewer"], "codex")

    def test_review_no_override_keeps_v160_behavior(self) -> None:
        self.verified_task("rev-plain", "claude")
        code, data, err, commands = self.review_real("rev-plain", "--model", "gpt-6.2-astra")
        self.assertEqual(code, 0, (data, err))
        self.assertEqual((data["report"]["reviewer"], data["report"]["model"]), ("codex", "gpt-6.2-astra"))
        self.assertNotIn("override_status", data)
        self.assertNotIn("active_override", data)


class RouteAdoptionTests(CliAdoptionCase):
    def route(self, *extra: str) -> tuple[dict, str]:
        code, out, err = self.cli("route", "--project", "repo-beta", "--tier", "2", "--repo", str(self.repo), "--json", *extra)
        self.assertEqual(code, 0, err)
        return json.loads(out), err

    def opposite_family(self, harness: str, critic: str) -> bool:
        registry = build_registry(self.cfg.harnesses)
        return registry[critic].family != registry[harness].family

    def test_route_executor_override_all_harness_kinds(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind.label):
                self.set_override(override_for(kind, reviewer=False))
                data, _ = self.route()
                self.assertEqual(data["recommended"], kind.harness)
                self.assertEqual(data["metrics"]["model"], kind.model)
                self.assertNotEqual(data["metrics"]["critic_harness"], kind.harness)
                self.assertTrue(self.opposite_family(kind.harness, data["metrics"]["critic_harness"]))
                self.assertEqual(
                    (data["metrics"]["critic_harness"], data["metrics"]["critic_model"], data["metrics"]["critic_effort"]),
                    pair_opposite_critic(kind.harness, tier=2, custom_harnesses=self.cfg.harnesses, author_model=kind.model),
                )

    def test_route_text_output_shows_the_overridden_executor_and_critic(self) -> None:
        self.set_override(override_for(KINDS[1], reviewer=False))
        code, out, err = self.cli("route", "--project", "repo-beta", "--tier", "2", "--repo", str(self.repo))
        self.assertEqual(code, 0, err)
        self.assertIn("Recommended executor for repo-beta (tier 2): codex", out)
        self.assertIn("model=gpt-6.1-sol", out)
        self.assertIn("Opposite critic:", out)
        self.assertNotIn("Opposite critic: codex", out)

    def test_route_reviewer_override_is_reported_as_the_critic(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind.label):
                self.set_override(override_for(kind, executor=False))
                data, _ = self.route()
                self.assertEqual((data["metrics"]["critic_harness"], data["metrics"]["critic_model"]), (kind.harness, kind.model))

    def test_route_ignore_override_and_no_override_match_v160(self) -> None:
        plain, _ = self.route()
        self.set_override(override_for(KINDS[1]))
        ignored, err = self.route("--ignore-override")
        self.assertEqual(ignored["recommended"], plain["recommended"])
        self.assertEqual(ignored["metrics"]["critic_harness"], plain["metrics"]["critic_harness"])
        self.assertEqual(err, "")
        self.assertNotIn("override_status", plain)
        forced, _ = self.route()
        self.assertEqual(forced["recommended"], "codex")


class FindingCTests(CliAdoptionCase):
    def test_cli_cut_to_review_enforced_same_vendor_never_downgrades(self) -> None:
        self.verified_task("fc-two", "codex")
        self.set_override(override_for(KINDS[1]))  # codex reviewer for a codex author: same vendor
        code, data, err, commands = self.review_real("fc-two", "--enforce-opposite-vendor")
        self.assertNotEqual(code, 0)
        self.assertEqual(commands, [])


class FindingDCliTests(CliAdoptionCase):
    def bad(self, state: str) -> None:
        write_bad_override(self.override_path, state)

    def assert_report(self, state: str, data: dict | None, err: str, *, where: str) -> None:
        self.assertIn(f"active override file is {state}", err, where)
        if data is not None:
            self.assertEqual(data["override_status"], state, where)
            self.assertIn(f"active override file is {state}", data["override_problem"], where)
            self.assertIn("pitloop use --reset", data["override_problem"], where)

    def test_finding_d_cli_status_reports_bad_override(self) -> None:
        self.seed_empty_state()
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                code, out, err = self.cli("status", "--json")
                self.assertEqual(code, 0, err)
                self.assert_report(state, json.loads(out), err, where="status --json")
                code, out, err = self.cli("status")
                self.assertEqual(code, 0, err)
                self.assertIn(f"active override file is {state}", err)

    def test_finding_d_cli_cut_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                data, err = self.cut(f"fd-cut-{state}", "--executor", "claude")
                self.assert_report(state, data, err, where="cut")
                self.assertEqual(data["task"]["executor"], "claude")  # resolves as v1.6.0, with a report

    def test_finding_d_cli_run_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                task_id = f"fd-run-{state}"
                self.cut(task_id, "--executor", "claude")
                self.bad(state)
                code, data, err, plans, _ = self.run_real(task_id)
                self.assertEqual(code, 0, err)
                self.assert_report(state, data, err, where="run")
                self.assertEqual(plans[0].executor, "claude")

    def test_finding_d_cli_review_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                task_id = f"fd-rev-{state}"
                self.verified_task(task_id, "claude")
                self.bad(state)
                code, data, err, _ = self.review_real(task_id)
                self.assertEqual(code, 0, (data, err))
                self.assert_report(state, data, err, where="review")

    def test_finding_d_cli_list_reports_bad_override(self) -> None:
        self.cut("fd-list", "--executor", "claude")
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                code, out, err = self.cli("list")
                self.assertEqual(code, 0, err)
                self.assertIn(f"active override file is {state}", err)
                code, out, err = self.cli("list", "--json")
                self.assertIsInstance(json.loads(out), list)  # the bare-list JSON shape never changes
                self.assertIn(f"active override file is {state}", err)

    def test_finding_d_cli_route_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                code, out, err = self.cli("route", "--project", "repo-beta", "--tier", "2", "--json")
                self.assertEqual(code, 0, err)
                self.assert_report(state, json.loads(out), err, where="route")

    def test_finding_d_cli_use_status_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                code, out, err = self.cli("use", "--status", "--json")
                self.assertEqual(code, 0, err)
                data = json.loads(out)
                self.assertIsNone(data["active_override"])
                self.assert_report(state, data, err, where="use --status --json")
                code, out, err = self.cli("use", "--status")
                self.assertNotIn("No active override", out)
                self.assertIn(f"active override file is {state}", err)

    def test_finding_d_cli_use_set_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                def save_then_break(override, path=None):
                    saved = save_active_override(override, path)
                    write_bad_override(Path(saved), state)
                    return saved

                self.clear_override()
                with mock.patch.object(cli, "save_active_override", side_effect=save_then_break):
                    code, out, err = self.cli("use", "codex", "--json")
                self.assertEqual(code, 1, err)
                self.assert_report(state, json.loads(out), err, where="use set")

    def test_ignore_override_silences_the_report_for_entry_points(self) -> None:
        self.bad("corrupt")
        data, err = self.cut("fd-ignore", "--executor", "claude", "--ignore-override")
        self.assertEqual(err, "")
        self.assertNotIn("override_problem", data)
        code, out, err = self.cli("route", "--project", "repo-beta", "--json", "--ignore-override")
        self.assertEqual(err, "")


class McpAdoptionCase(McpTestCase):
    def new_server(self):
        config = self.tmp / "adoption-config.json"
        config.write_text(json.dumps(HARNESS_CONFIG), encoding="utf-8")
        self.config = config
        return mcp_server.PitloopMcpServer(
            db_path=self.db, state_path=self.state, config_path=config, skills_dir=self.tmp / "no-global-skills",
            pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="name status\n", stderr=""),
        )

    def setUp(self) -> None:
        super().setUp()
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        scrub_ambient_env(self.tmp, self.config)
        os.environ["PITLOOP_PROFILES_PATH"] = str(self.tmp / "no-profiles.toml")
        os.environ.update(GIT_ENV_FOR_MCP)
        self.override_path = Path(os.environ["OCX_ACTIVE_OVERRIDE_PATH"])
        self.cfg = load_config(self.config)

    def set_override(self, override: ActiveOverride) -> None:
        if self.override_path.is_dir():
            self.override_path.rmdir()
        save_active_override(override)

    def events(self, task_id: str) -> list[str]:
        return [r[0] for r in self.rows("SELECT source FROM task_events WHERE task_id = ? ORDER BY event_id", (task_id,))]

    def clear_override(self) -> None:
        if self.override_path.is_dir():
            self.override_path.rmdir()
        self.override_path.unlink(missing_ok=True)

    def dispatch(self, repo: Path, task_id: str, **extra: object) -> tuple[dict, bool]:
        args = {
            "task_id": task_id, "repo": str(repo), "goal": "Add a helper module", "allowed_paths": ["src/"],
            "acceptance_cmd": f"{sys.executable} -c \"import sys; sys.exit(0)\"", "tier": 2, **extra,
        }
        return self.call("pitloop_dispatch", args)

    def launch_ok(self) -> mock.Mock:
        fake = mock.Mock(return_value=subprocess.CompletedProcess(
            [], 0, stdout='{"pane_id": "p-7", "backend": "pool"}\n', stderr=""))
        self.server.runner = fake
        return fake

    def fake_critic(self):
        def critic(task, **kwargs):
            return CriticReport(
                project=task.project, task_id=task.task_id, round_num=kwargs["round_num"],
                reviewer=kwargs["reviewer"] or "codex", model=kwargs["model"] or "auto",
                base_sha=kwargs["base_sha"], head_sha=kwargs["head_sha"],
                verdict="approve", blockers=(), notes=(), summary="ok",
                duration_sec=0.1, created_at="2026-01-01T00:00:00Z",
            )
        return mock.patch.object(mcp_server, "run_critic_review", side_effect=critic)

    def gate_ready(self, repo: Path, task_id: str, author: str, **extra: object) -> None:
        payload, is_error = self.dispatch(repo, task_id, executor=author, **extra)
        self.assertFalse(is_error, payload)
        self.commit_change(Path(payload["task"]["worktree"]), f"src/{task_id.replace('-', '_')}.py")


GIT_ENV_FOR_MCP = {
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.com", "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
}


class RunClass1MatrixTests(CliAdoptionCase):
    """Stored x override x --executor x --profile, through the real run (direct plan and --pool child argv)."""

    STORED = {
        "same": ("claude", "claude-opus-5-5"),
        "other": ("codex", "gpt-6.1-sol"),
    }
    OVERRIDES = ("none", "executor-only", "executor-with-model")

    def launched(self, task_id: str, flags: tuple[str, ...], pool: bool) -> tuple[str, str]:
        code, _data, err, plans, argvs = self.run_real(task_id, *flags, pool=pool)
        self.assertEqual(code, 0, err)
        if pool:
            child = argvs[0]
            return child[child.index("--executor") + 1], child[child.index("--model") + 1]
        return plans[0].executor, plans[0].model

    def expected(self, stored: tuple[str, str], override: str, executor_flag: str, profile: bool):
        """The exact (harness, model), or None when the executor is chosen by routing."""
        stored_harness, stored_model = stored
        cheap = {"claude": resolve_profile_model("claude", "cheap"), "codex": resolve_profile_model("codex", "cheap")}
        default = {"claude": get_adapter("claude").default_model, "codex": get_adapter("codex").default_model}
        if override == "executor-with-model":
            return "claude", "claude-opus-5-5"  # the override model beats --profile and everything stored
        if override == "executor-only":
            harness = "claude"  # forced; an explicit conflicting or "auto" executor never changes it
            if profile:
                return harness, cheap[harness]
            return harness, stored_model if stored_harness == harness else default[harness]
        if executor_flag == "auto":
            return None
        harness = "codex" if executor_flag == "explicit" else stored_harness
        if profile:
            return harness, cheap[harness]
        return harness, stored_model if stored_harness == harness else default[harness]

    def test_class_1_full_matrix_direct_and_pool(self) -> None:
        for stored_name, stored in self.STORED.items():
            for override in self.OVERRIDES:
                for executor_flag in ("omitted", "auto", "explicit"):
                    for profile in (True, False):
                        for pool in (False, True):
                            label = (stored_name, override, executor_flag, profile, pool)
                            with self.subTest(case=label):
                                self.counter = getattr(self, "counter", 0) + 1
                                task_id = f"m{self.counter}"
                                self.clear_override()
                                self.cut(task_id, "--executor", stored[0], "--model", stored[1])
                                if override == "executor-only":
                                    save_active_override(ActiveOverride(
                                        executor="claude", updated_at=datetime.now(timezone.utc).isoformat()))
                                elif override == "executor-with-model":
                                    save_active_override(ActiveOverride(
                                        executor="claude", executor_model="claude-opus-5-5",
                                        updated_at=datetime.now(timezone.utc).isoformat()))
                                flags: tuple[str, ...] = ()
                                if executor_flag == "auto":
                                    flags += ("--executor", "auto")
                                elif executor_flag == "explicit":
                                    flags += ("--executor", "codex")
                                if profile:
                                    flags += ("--profile", "cheap")
                                harness, model = self.launched(task_id, flags, pool)
                                want = self.expected(stored, override, executor_flag, profile)
                                if want is not None:
                                    self.assertEqual((harness, model), want)
                                else:  # rerouted: any harness, but never a foreign model
                                    self.assertTrue(model_compatible_with_harness(harness, model), (harness, model))
                                    if profile:
                                        self.assertEqual(model, resolve_profile_model(harness, "cheap"))


class EntryInspectionTests(CliAdoptionCase):
    """Class 3: the override file is inspected at entry, before any early return or refusal."""

    def bad(self, state: str) -> None:
        write_bad_override(self.override_path, state)

    def seen(self, state: str, err: str, where: str) -> None:
        self.assertIn(f"active override file is {state}", err, where)

    def test_review_detach_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                task_id = f"det-{state}"
                self.verified_task(task_id, "claude")
                self.bad(state)
                with mock.patch.object(cli.subprocess, "Popen", return_value=mock.Mock(pid=4242)) as popen:
                    code, out, err = self.cli("review", task_id, "--detach", "--json")
                self.assertEqual(code, 0, err)
                popen.assert_called_once()
                data = json.loads(out)
                self.assertTrue(data["detached"])
                self.assertEqual(data["override_status"], state)
                self.assertIn(f"active override file is {state}", data["override_problem"])
                self.seen(state, err, "review --detach")

    def test_review_dry_run_and_refusal_report_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                task_id = f"rdr-{state}"
                self.verified_task(task_id, "claude")
                self.bad(state)
                code, out, err = self.cli("review", task_id, "--dry-run", "--json")
                self.assertEqual(code, 0, err)
                self.seen(state, err, "review --dry-run")
                self.assertEqual(json.loads(out)["override_status"], state)
                # An early refusal (override reason too short) still names the bad file first.
                code, _out, err = self.cli("review", task_id, "--override", "short")
                self.assertNotEqual(code, 0)
                self.seen(state, err, "review early refusal")

    def test_run_dry_run_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                task_id = f"rdry-{state}"
                self.cut(task_id, "--executor", "claude")
                self.bad(state)
                code, out, err = self.cli("run", task_id, "--dry-run", "--json")
                self.assertEqual(code, 0, err)
                self.seen(state, err, "run --dry-run")
                self.assertEqual(json.loads(out)["override_status"], state)
                # A refusal before the launch (missing prompt file) also names the bad file.
                code, _out, err = self.cli("run", task_id, "--prompt-file", str(self.root / "missing.md"))
                self.assertNotEqual(code, 0)
                self.seen(state, err, "run early refusal")

    def test_cut_early_refusal_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                code, _out, err = self.cli(
                    "cut", f"early-{state}", "--repo", str(self.repo), "--prompt-file", str(self.root / "missing.md"),
                )
                self.assertNotEqual(code, 0)
                self.seen(state, err, "cut early refusal")

    def test_route_early_refusal_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                code, _out, err = self.cli("route", "--packet", str(self.root / "missing.md"))
                self.assertNotEqual(code, 0)
                self.seen(state, err, "route early refusal")

    def test_list_all_profiles_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                code, _out, err = self.cli("list", "--all-profiles")
                self.assertEqual(code, 0, err)
                self.seen(state, err, "list --all-profiles")


class McpDispatchAdoptionTests(McpAdoptionCase):
    def test_dispatch_launch_all_request_shapes_all_harness_kinds(self) -> None:
        repo = self.make_repo()
        for kind in KINDS:
            for shape in SHAPES:
                with self.subTest(kind=kind.label, shape=shape.name):
                    self.set_override(override_for(kind))
                    fake = self.launch_ok()
                    task_id = f"mcp-{kind.label}-{shape.name}"
                    payload, is_error = self.dispatch(repo, task_id, launch=True, **request_args(kind, shape))
                    self.assertFalse(is_error, payload)
                    want = (kind.harness, resolve_model_for_harness(kind.harness, expected_model(kind, shape), custom=self.cfg.harnesses))
                    self.assertEqual((payload["task"]["executor"], payload["task"]["model"]), want)
                    contract = json.loads(Path(payload["contract_path"]).read_text(encoding="utf-8"))
                    self.assertEqual((contract["executor"], contract["model"]), want)
                    self.assertEqual(
                        self.rows("SELECT executor, model FROM tasks WHERE task_id = ?", (task_id,)), [want],
                    )
                    argv = fake.call_args.args[0]
                    self.assertIn("--pool", argv)
                    self.assertEqual(argv[argv.index("--executor") + 1], kind.harness)
                    self.assertEqual(argv[argv.index("--model") + 1], want[1])
                    self.assertNotIn("--ignore-override", argv)

    def test_dispatch_no_override_keeps_v160_behavior(self) -> None:
        repo = self.make_repo()
        fake = self.launch_ok()
        payload, is_error = self.dispatch(repo, "mcp-plain", launch=True, executor="codex", model="gpt-6.2-astra")
        self.assertFalse(is_error, payload)
        self.assertEqual((payload["task"]["executor"], payload["task"]["model"]), ("codex", "gpt-6.2-astra"))
        self.assertNotIn("override_status", payload)
        self.assertNotIn("--ignore-override", fake.call_args.args[0])
        by_model, _ = self.dispatch(repo, "mcp-plain-model", model="claude-opus-5-5")
        self.assertEqual(by_model["task"]["executor"], "claude")

    def test_dispatch_ignore_override_records_audit_event(self) -> None:
        repo = self.make_repo()
        self.set_override(override_for(KINDS[1]))
        self.launch_ok()
        forced, _ = self.dispatch(repo, "mcp-forced", executor="claude")
        self.assertEqual(forced["task"]["executor"], "codex")
        self.assertTrue(any("pass --ignore-override to bypass" in w for w in forced["warnings"]))
        self.assertNotIn("cut:ignore-override", self.events("mcp-forced"))
        bypass, _ = self.dispatch(repo, "mcp-bypass", executor="claude", ignore_override=True)
        self.assertEqual(bypass["task"]["executor"], "claude")
        self.assertEqual(self.events("mcp-bypass").count("cut:ignore-override"), 1)
        dry, _ = self.dispatch(repo, "mcp-dry", executor="claude", ignore_override=True, dry_run=True)
        self.assertEqual(dry["route"]["executor"], "claude")
        self.assertEqual(self.events("mcp-dry"), [])

    def test_schemas_declare_ignore_override(self) -> None:
        by_name = {tool["name"]: tool for tool in mcp_server.TOOL_DEFINITIONS}
        for name in ("pitloop_dispatch", "pitloop_gate"):
            prop = by_name[name]["inputSchema"]["properties"]["ignore_override"]
            self.assertEqual((prop["type"], prop["default"]), ("boolean", False))


class McpGateAdoptionTests(McpAdoptionCase):
    def test_gate_all_request_shapes_all_harness_kinds(self) -> None:
        repo = self.make_repo()
        for kind in KINDS:
            for shape in SHAPES:
                with self.subTest(kind=kind.label, shape=shape.name):
                    task_id = f"gate-{kind.label}-{shape.name}"
                    self.gate_ready(repo, task_id, kind.author)
                    self.set_override(override_for(kind))
                    args = {"task_id": task_id, "run_review": True}
                    if shape.harness == "match":
                        args["reviewer"] = kind.harness
                    elif shape.harness == "conflict":
                        args["reviewer"] = kind.conflict
                    if shape.model == "compatible":
                        args["model"] = kind.other
                    elif shape.model == "foreign":
                        args["model"] = kind.foreign
                    with self.fake_critic() as critic:
                        payload, is_error = self.call("pitloop_gate", args)
                    self.assertFalse(is_error, payload)
                    self.assertEqual(critic.call_args.kwargs["reviewer"], kind.harness)
                    self.assertEqual(critic.call_args.kwargs["model"], expected_model(kind, shape))
                    self.assertIs(critic.call_args.kwargs["enforce_opposite_vendor"], True)

    def test_gate_enforced_same_vendor_override_fails_closed(self) -> None:
        repo = self.make_repo()
        self.gate_ready(repo, "gate-fc", "claude")
        self.set_override(override_for(KINDS[0]))  # claude reviewer for a claude author
        # The real critic runs; only its subprocess is replaced, and it must never be reached.
        runner = mock.Mock(return_value=subprocess.CompletedProcess([], 0, APPROVE, ""))
        self.server.critic_runner = runner
        self.server.critic_available_fn = lambda name: True
        payload, is_error = self.call("pitloop_gate", {"task_id": "gate-fc", "run_review": True})
        explicit, explicit_error = self.call(
            "pitloop_gate", {"task_id": "gate-fc", "run_review": True, "reviewer": "codex"},
        )
        for result, failed in ((payload, is_error), (explicit, explicit_error)):
            stage2 = result.get("stage2") or {}
            self.assertFalse(result.get("passed"), result)
            self.assertTrue(failed or stage2.get("verdict") != "approve", result)
            self.assertNotEqual(stage2.get("state"), "ready_to_merge", result)
        runner.assert_not_called()

    def test_gate_ignore_override_lets_the_explicit_reviewer_run(self) -> None:
        repo = self.make_repo()
        self.gate_ready(repo, "gate-ignore", "claude")
        self.set_override(override_for(KINDS[0]))
        with self.fake_critic() as critic:
            payload, is_error = self.call(
                "pitloop_gate", {"task_id": "gate-ignore", "run_review": True, "reviewer": "codex", "ignore_override": True},
            )
        self.assertFalse(is_error, payload)
        self.assertEqual(critic.call_args.kwargs["reviewer"], "codex")

    def test_gate_no_override_keeps_v160_behavior(self) -> None:
        repo = self.make_repo()
        self.gate_ready(repo, "gate-plain", "claude")
        with self.fake_critic() as critic:
            payload, is_error = self.call("pitloop_gate", {"task_id": "gate-plain", "run_review": True, "model": "gpt-6.2-astra"})
        self.assertFalse(is_error, payload)
        self.assertEqual((critic.call_args.kwargs["reviewer"], critic.call_args.kwargs["model"]), ("codex", "gpt-6.2-astra"))
        self.assertNotIn("override_status", payload)


class FindingDMcpTests(McpAdoptionCase):
    def bad(self, state: str) -> None:
        write_bad_override(self.override_path, state)

    def test_finding_d_mcp_dispatch_reports_bad_override(self) -> None:
        repo = self.make_repo()
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                for dry in (True, False):
                    payload, is_error = self.dispatch(repo, f"fd-mcp-{state}-{dry}", executor="claude", dry_run=dry)
                    self.assertFalse(is_error, payload)
                    self.assertEqual(payload["override_status"], state)
                    self.assertIn(f"active override file is {state}", payload["override_problem"])
                    self.assertIn(payload["override_problem"], payload["warnings"])

    def test_finding_d_mcp_dispatch_refusal_reports_bad_override(self) -> None:
        repo = self.make_repo()
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                payload, is_error = self.dispatch(repo, f"fd-refuse-{state}", executor="no-such-harness")
                self.assertTrue(is_error, payload)
                self.assertEqual(payload["override_status"], state, payload)
                self.assertIn(f"active override file is {state}", payload["override_problem"])

    def test_finding_d_mcp_gate_reports_bad_override(self) -> None:
        repo = self.make_repo()
        fail_cmd = f"{sys.executable} -c \"import sys; sys.exit(1)\""
        cases = (
            ("verify-only", {}, {}),
            ("stage1-fails", {"run_review": True}, {"acceptance_cmd": fail_cmd}),
            ("stage1-passes", {"run_review": True}, {}),
            ("parallel-review", {"run_review": True, "parallel_review": True}, {}),
        )
        for state in BAD_STATES:
            for label, gate_args, dispatch_args in cases:
                with self.subTest(state=state, case=label):
                    task_id = f"fd-gate-{state}-{label}"
                    self.clear_override()
                    self.gate_ready(repo, task_id, "claude", **dispatch_args)
                    self.bad(state)
                    with self.fake_critic():
                        payload, _is_error = self.call("pitloop_gate", {"task_id": task_id, **gate_args})
                    self.assertEqual(payload["override_status"], state, payload)
                    self.assertIn(f"active override file is {state}", payload["override_problem"])
                    self.assertEqual(payload["warnings"].count(payload["override_problem"]), 1, payload)

    def test_finding_d_mcp_status_reports_bad_override(self) -> None:
        for state in BAD_STATES:
            with self.subTest(state=state):
                self.bad(state)
                payload, is_error = self.call("pitloop_status", {"include_pool": False})
                self.assertFalse(is_error, payload)
                self.assertEqual(payload["override_status"], state)
                self.assertIn(f"active override file is {state}", payload["override_problem"])
                self.assertIn(payload["override_problem"], payload["warnings"])
                self.assertNotIn("active_override", payload)

    def test_healthy_or_ignored_files_add_no_report(self) -> None:
        repo = self.make_repo()
        payload, _ = self.call("pitloop_status", {"include_pool": False})
        self.assertNotIn("override_status", payload)
        self.bad("corrupt")
        ignored, _ = self.dispatch(repo, "fd-ignored", executor="claude", ignore_override=True, dry_run=True)
        self.assertNotIn("override_problem", ignored)


class NamedRegressionTests(CliAdoptionCase):
    def test_r1_b1_matching_harness_foreign_model_rejected(self) -> None:
        # Executor: a model of another vendor never rides on the matching override harness.
        self.set_override(override_for(KINDS[1]))
        data, err = self.cut("r1b1-exec", "--executor", "codex", "--model", "claude-opus-5-5")
        self.assertEqual((data["task"]["executor"], data["task"]["model"]), ("codex", "gpt-6.1-sol"))
        self.assertIn("pass --ignore-override to bypass", err)
        self.cut("r1b1-run", "--executor", "claude")
        self.set_override(override_for(KINDS[1]))
        code, _, err, plans, _ = self.run_real("r1b1-run", "--executor", "codex", "--model", "claude-opus-5-5")
        self.assertEqual((plans[0].executor, plans[0].model), ("codex", "gpt-6.1-sol"))
        # Reviewer: the same rule for the critic.
        self.verified_task("r1b1-rev", "claude")
        self.set_override(override_for(KINDS[1]))
        code, data, err, _ = self.review_real("r1b1-rev", "--reviewer", "codex", "--model", "claude-opus-5-5")
        self.assertEqual(code, 0, (data, err))
        self.assertEqual((data["report"]["reviewer"], data["report"]["model"]), ("codex", "gpt-6.1-sol"))

    def test_r1_b3_route_executor_only_override_recomputes_opposite_critic(self) -> None:
        for kind in KINDS:
            with self.subTest(kind=kind.label):
                self.set_override(override_for(kind, reviewer=False))
                code, out, err = self.cli("route", "--project", "repo-beta", "--tier", "2", "--repo", str(self.repo), "--json")
                self.assertEqual(code, 0, err)
                metrics = json.loads(out)["metrics"]
                registry = build_registry(self.cfg.harnesses)
                self.assertNotEqual(registry[metrics["critic_harness"]].family, registry[kind.harness].family)
                self.assertEqual(
                    metrics["critic_harness"],
                    pair_opposite_critic(kind.harness, tier=2, custom_harnesses=self.cfg.harnesses, author_model=kind.model)[0],
                )

    def test_r2_b1_sibling_and_multiprovider_compatible_models_preserved(self) -> None:
        for kind in KINDS:
            if kind.label not in ("sibling-gemini", "sibling-agy", "multi-provider"):
                continue
            with self.subTest(kind=kind.label):
                self.set_override(override_for(kind))
                data, _ = self.cut(f"r2-{kind.label}", "--executor", kind.harness, "--model", kind.other)
                self.assertEqual(data["task"]["model"], kind.other)
        self.set_override(override_for(KINDS[5]))
        for model in ("claude-opus-5-5", "gpt-6.1-sol", "gemini-4-hydrogen-low"):
            with self.subTest(multi_provider_model=model):
                data, _ = self.cut(f"r2-aider-{model}", "--model", model)
                self.assertEqual((data["task"]["executor"], data["task"]["model"]), ("aider", model))

    def test_r3_b1_compatible_model_only_all_callers(self) -> None:
        for kind in KINDS:
            shape = SHAPES[3]
            with self.subTest(kind=kind.label):
                self.set_override(override_for(kind))
                data, _ = self.cut(f"r3-cut-{kind.label}", "--model", kind.other)
                self.assertEqual((data["task"]["executor"], data["task"]["model"]), (kind.harness, kind.other))
                self.clear_override()
                self.cut(f"r3-run-{kind.label}", "--executor", kind.author)
                self.set_override(override_for(kind))
                code, _, err, plans, _ = self.run_real(f"r3-run-{kind.label}", "--model", kind.other)
                self.assertEqual((plans[0].executor, plans[0].model), (kind.harness, kind.other))
                self.verified_task(f"r3-rev-{kind.label}", kind.author)
                self.set_override(override_for(kind))
                code, data, err, _ = self.review_real(f"r3-rev-{kind.label}", "--model", kind.other)
                self.assertEqual(code, 0, (data, err))
                self.assertEqual((data["report"]["reviewer"], data["report"]["reviewer_requested_model"]), (kind.harness, kind.other))


class McpNamedRegressionTests(McpAdoptionCase):
    def test_r1_b2_mcp_dispatch_launch_forwards_ignore_override(self) -> None:
        repo = self.make_repo()
        self.set_override(override_for(KINDS[1]))
        fake = self.launch_ok()
        payload, is_error = self.dispatch(repo, "b2", executor="claude", launch=True, ignore_override=True)
        self.assertFalse(is_error, payload)
        argv = fake.call_args.args[0]
        self.assertIn("--ignore-override", argv)
        self.assertEqual(argv[argv.index("--executor") + 1], "claude")
        # Feed the same argv to the real CLI pool parent: the nested child argv keeps the flag.
        CapturingPool.plans, CapturingPool.argvs = [], []
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "ExecutorPoolBackend", CapturingPool), \
                mock.patch.object(cli, "resolve_pool_session", return_value=""), \
                mock.patch.object(cli, "resolve_pool_tab", return_value=""), \
                contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(list(argv[argv.index("ocx.cli") + 1:]))
        self.assertEqual(code, 0, stderr.getvalue())
        child = CapturingPool.argvs[0]
        self.assertIn("--ignore-override", child)
        self.assertEqual(child[child.index("--executor") + 1], "claude")
        self.assertEqual(self.events("b2").count("cut:ignore-override"), 1)
        self.assertEqual(self.events("b2").count("run:ignore-override"), 1)

    def test_r3_b1_compatible_model_only_mcp_callers(self) -> None:
        repo = self.make_repo()
        for kind in KINDS:
            with self.subTest(kind=kind.label):
                self.set_override(override_for(kind))
                payload, is_error = self.dispatch(repo, f"r3-mcp-{kind.label}", model=kind.other)
                self.assertFalse(is_error, payload)
                self.assertEqual((payload["task"]["executor"], payload["task"]["model"]), (kind.harness, kind.other))
                gate_task = f"r3-gate-{kind.label}"
                self.gate_ready(repo, gate_task, kind.author)
                with self.fake_critic() as critic:
                    payload, is_error = self.call("pitloop_gate", {"task_id": gate_task, "run_review": True, "model": kind.other})
                self.assertFalse(is_error, payload)
                self.assertEqual((critic.call_args.kwargs["reviewer"], critic.call_args.kwargs["model"]), (kind.harness, kind.other))


class SourceHygieneTests(unittest.TestCase):
    SRC = Path(cli.__file__).resolve().parent

    def test_cli_has_no_infer_harness_from_model_or_load_active_override(self) -> None:
        text = (self.SRC / "cli.py").read_text(encoding="utf-8")
        self.assertNotIn("infer_harness_from_model", text)
        self.assertNotIn("load_active_override", text)

    def test_mcp_keeps_infer_harness_from_model_only_for_delegate(self) -> None:
        text = (self.SRC / "mcp_server.py").read_text(encoding="utf-8")
        self.assertNotIn("load_active_override", text)
        uses = [line for line in text.splitlines() if "infer_harness_from_model(" in line]
        self.assertEqual(len(uses), 1, uses)
        delegate = text.index("def _tool_delegate")
        self.assertGreater(text.index(uses[0]), delegate)

    def test_no_skip_test_in_this_suite(self) -> None:
        for name in ("test_v161_override_caller_adoption.py", "test_use_override_and_receipts.py"):
            text = (Path(__file__).resolve().parent / name).read_text(encoding="utf-8")
            self.assertNotIn("skip" + "Test", text, name)


if __name__ == "__main__":
    unittest.main()
