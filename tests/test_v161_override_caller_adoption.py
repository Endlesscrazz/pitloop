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

from concurrent.futures import ThreadPoolExecutor
import shutil

BASE_SHA = "372cdda8f5ebb583f25c9895f623030150dc505b"
OVERRIDE_PIN_SHA = "23394d062eb9cc502fedfe40317e2d3e3c94fc02"
REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = REPO_ROOT / "tests" / "fixtures" / "v161_no_override_characterization_372cdda.json"
GENERATOR_COMMAND = (
    "PYTHONPATH=. python3 tests/test_v161_override_caller_adoption.py "
    "--generate-no-override-fixture <out>"
)

# The widened probe: the exact reference probe verified row for row by Pitloop-audit. Only the scratch
# directory root honours PROBE_TMP, so the caller can clean up after it.
PROBE_RUNNER = r'''
import contextlib, io, json, os, sqlite3, subprocess, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

src_dir = Path(sys.argv[1])
mode = sys.argv[2]  # "no_override" or "head_override_alias"
SECTIONS = set((os.environ.get("PROBE_SECTIONS") or "all").split(","))


def want(name):
    return "all" in SECTIONS or name in SECTIONS

sys.path.insert(0, str(src_dir / "src"))

from ocx import cli, critic as ocx_critic, mcp_server
from ocx.active_override import ActiveOverride, save_active_override
from ocx.schema import BackendHandle

APPROVE_JSON = json.dumps({
    "verdict": "approve",
    "summary": "ok",
    "blockers": [],
    "notes": [],
    "reviewed_files": ["src/app.py"],
})

HARNESS_CONFIG = {
    "harnesses": {
        "mycustom": {
            "family": "mycustom-labs",
            "executable": sys.executable,
            "default_model": "mycustom-1",
            "model_provider": "google",
            "argv_template": ["-B", "-c", "pass"],
            "critic_argv_template": ["-B", "-c", "pass"],
            "profile_models": {"cheap": "mycustom-1", "standard": "mycustom-1", "frontier": "mycustom-2"},
        },
        "aider": {"bundled": True},
    },
}

root = Path(tempfile.mkdtemp(prefix="pitloop-wide-probe-", dir=os.environ.get("PROBE_TMP") or "/tmp"))
cfg_dir = root / "cfg"
data_dir = root / "data"
home_dir = root / "home"
bin_dir = root / "bin"
for d in (cfg_dir, data_dir, home_dir, bin_dir):
    d.mkdir()
for tool_name in ("aider", "pitloop", "claude", "codex", "agy", "gemini"):
    stub = bin_dir / tool_name
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)

cfg_path = cfg_dir / "config.json"
cfg_path.write_text(json.dumps(HARNESS_CONFIG), encoding="utf-8")
models_path = cfg_dir / "models.toml"
models_path.write_text("", encoding="utf-8")
override_path = cfg_dir / "active-override.json"
db_path = data_dir / "ocx.db"
state_path = data_dir / "state.json"

repo = root / "repo"
repo.mkdir()
env_git = {
    "PATH": "/opt/homebrew/bin:/usr/bin:/bin",
    "HOME": str(home_dir),
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Probe",
    "GIT_AUTHOR_EMAIL": "probe@example.com",
    "GIT_COMMITTER_NAME": "Probe",
    "GIT_COMMITTER_EMAIL": "probe@example.com",
}
subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True, env=env_git)
(repo / "src").mkdir()
(repo / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
subprocess.run(["git", "add", "src/app.py"], cwd=repo, check=True, env=env_git)
subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, env=env_git)

os.environ.clear()
os.environ.update({
    "PATH": f"{bin_dir}:/opt/homebrew/bin:/usr/bin:/bin",
    "HOME": str(home_dir),
    "CODEX_HOME": str(home_dir / ".codex"),
    "XDG_CONFIG_HOME": str(cfg_dir),
    "XDG_DATA_HOME": str(data_dir),
    "OCX_CONFIG_PATH": str(cfg_path),
    "OCX_MODELS_PATH": str(models_path),
    "OCX_ACTIVE_OVERRIDE_PATH": str(override_path),
    "OCX_DISABLE_PLANNER_NOTIFY": "1",
    "PITLOOP_PROFILES_PATH": str(root / "no-profiles.toml"),
    "PITLOOP_AUTO_MW": "0",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Probe",
    "GIT_AUTHOR_EMAIL": "probe@example.com",
    "GIT_COMMITTER_NAME": "Probe",
    "GIT_COMMITTER_EMAIL": "probe@example.com",
})


def fake_route(*args, **kwargs):
    return SimpleNamespace(
        recommended="codex",
        confidence="high",
        reason="probe-route",
        metrics={
            "model": "gpt-6.1-sol",
            "profile": kwargs.get("profile") or "standard",
            "effort": "medium",
            "critic_harness": "claude",
            "critic_model": "claude-sonnet-5-5",
            "critic_effort": "high",
        },
    )


class FakeInPlace:
    name = "inplace"
    plans = []
    def __init__(self, *a, **kw):
        pass
    def launch(self, plan, **kw):
        FakeInPlace.plans.append((plan.executor, plan.model))
        on_launch = kw.get("on_launch")
        if on_launch is not None:
            on_launch(None)
        return BackendHandle(backend="inplace", pid=123, exit_code=0, message="ok")


class FakePool:
    name = "pool"
    plans = []
    argvs = []
    def __init__(self, **kw):
        self.builder = kw["ocx_argv_builder"]
    def launch(self, plan, **kw):
        FakePool.plans.append((plan.executor, plan.model))
        FakePool.argvs.append(self.builder("p-9"))
        return BackendHandle(backend="pool", pane_id="p-9")


def extract_flag(argv, flag):
    if flag in argv:
        idx = argv.index(flag)
        if idx + 1 < len(argv):
            return argv[idx + 1]
    return None


def norm_err(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return lines[-1][:140] if lines else ""


exec_forms = [
    ("omitted", []),
    ("auto", ["--executor", "auto"]),
    ("claude", ["--executor", "claude"]),
    ("codex", ["--executor", "codex"]),
    ("alias-opus", ["--executor", "opus"]),
    ("alias-sonnet", ["--executor", "sonnet"]),
    ("alias-hydrogen", ["--executor", "hydrogen"]),
    ("custom", ["--executor", "mycustom"]),
    ("multi-provider", ["--executor", "aider"]),
]

model_forms = [
    ("omitted", []),
    ("mapped-claude", ["--model", "claude-opus-5-5"]),
    ("mapped-codex", ["--model", "gpt-6.1-sol"]),
    ("token-cheap", ["--model", "cheap"]),
    ("unmapped-id", ["--model", "custom-model-v9"]),
]

profile_forms = [
    ("no-prof", []),
    ("prof-cheap", ["--profile", "cheap"]),
]

if mode == "no_override":
    results = {}
    counter = 0

    with mock.patch.object(cli, "suggest_route", side_effect=fake_route), \
         mock.patch.object(cli, "InPlaceBackend", FakeInPlace), \
         mock.patch.object(cli, "ExecutorPoolBackend", FakePool), \
         mock.patch.object(cli, "select_backend", return_value=FakeInPlace()), \
         mock.patch.object(cli, "resolve_pool_session", return_value=""), \
         mock.patch.object(cli, "resolve_pool_tab", return_value=""):

        # 1. CUT
        for ef, eargs in (exec_forms if want("cut") else []):
            for mf, margs in model_forms:
                for pf, pargs in profile_forms:
                    counter += 1
                    tid = f"cut-{counter}"
                    out, err = io.StringIO(), io.StringIO()
                    argv = [
                        "cut", tid, "--repo", str(repo), "--db", str(db_path), "--state-out", str(state_path),
                        "--config-path", str(cfg_path), "--goal", "probe", "--no-acceptance", "--json",
                        *eargs, *margs, *pargs,
                    ]
                    try:
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = cli.main(argv)
                        if rc == 0:
                            data = json.loads(out.getvalue())
                            results[f"cut|{ef}|{mf}|{pf}"] = [data["task"]["executor"], data["task"]["model"]]
                        else:
                            results[f"cut|{ef}|{mf}|{pf}"] = ["ERR", f"rc={rc}: {norm_err(err.getvalue())}"]
                    except Exception as exc:
                        results[f"cut|{ef}|{mf}|{pf}"] = ["EXC", f"{type(exc).__name__}: {str(exc)[:140]}"]

        # 2 & 3. RUN (direct + --pool)
        stored_specs = [
            ("stored=claude/opus", ["--executor", "claude", "--model", "claude-opus-5-5"]),
            ("stored=claude/none", ["--executor", "claude"]),
            ("stored=codex/sol", ["--executor", "codex", "--model", "gpt-6.1-sol"]),
            ("stored=agy/flash", ["--executor", "agy", "--model", "gemini-4-flash"]),
            ("stored=aider/gpt", ["--executor", "aider", "--model", "gpt-6.1-sol"]),
        ]
        for s_idx, (s_label, s_args) in enumerate(stored_specs):
            if not want(f"stored{s_idx}"):
                continue
            base_tid = f"stored-{s_idx}"
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main([
                    "cut", base_tid, "--repo", str(repo), "--db", str(db_path), "--state-out", str(state_path),
                    "--config-path", str(cfg_path), "--goal", "probe", "--no-acceptance", "--json", *s_args,
                ])
            assert rc == 0, err.getvalue()

            for ef, eargs in exec_forms:
                for mf, margs in model_forms:
                    for pf, pargs in profile_forms:
                        # direct
                        FakeInPlace.plans.clear()
                        out, err = io.StringIO(), io.StringIO()
                        argv = [
                            "run", base_tid, "--project", "repo", "--db", str(db_path), "--state-out", str(state_path),
                            "--config-path", str(cfg_path), "--backend", "inplace", "--json",
                            *eargs, *margs, *pargs,
                        ]
                        try:
                            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                                rc = cli.main(argv)
                            if rc == 0 and FakeInPlace.plans:
                                results[f"run({s_label})|{ef}|{mf}|{pf}"] = list(FakeInPlace.plans[-1])
                            else:
                                results[f"run({s_label})|{ef}|{mf}|{pf}"] = ["ERR", f"rc={rc}: {norm_err(err.getvalue())}"]
                        except Exception as exc:
                            results[f"run({s_label})|{ef}|{mf}|{pf}"] = ["EXC", f"{type(exc).__name__}: {str(exc)[:140]}"]

                        # --pool
                        FakePool.plans.clear()
                        FakePool.argvs.clear()
                        out, err = io.StringIO(), io.StringIO()
                        argv = [
                            "run", base_tid, "--project", "repo", "--db", str(db_path), "--state-out", str(state_path),
                            "--config-path", str(cfg_path), "--pool", "--json",
                            *eargs, *margs, *pargs,
                        ]
                        try:
                            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                                rc = cli.main(argv)
                            if rc == 0 and FakePool.argvs:
                                child = FakePool.argvs[-1]
                                results[f"run-pool({s_label})|{ef}|{mf}|{pf}"] = [
                                    extract_flag(child, "--executor"),
                                    extract_flag(child, "--model"),
                                ]
                            else:
                                results[f"run-pool({s_label})|{ef}|{mf}|{pf}"] = ["ERR", f"rc={rc}: {norm_err(err.getvalue())}"]
                        except Exception as exc:
                            results[f"run-pool({s_label})|{ef}|{mf}|{pf}"] = ["EXC", f"{type(exc).__name__}: {str(exc)[:140]}"]

        # 4. REVIEW (real run_critic_review; only critic subprocess is faked!)
        rev_tid = "rev-base"
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main([
                "cut", rev_tid, "--repo", str(repo), "--db", str(db_path), "--state-out", str(state_path),
                "--config-path", str(cfg_path), "--goal", "probe review", "--tier", "2",
                "--executor", "codex", "--acceptance", f"{sys.executable} -c 'import sys; sys.exit(0)'", "--json",
            ])
        assert rc == 0, err.getvalue()
        rev_wt = Path(json.loads(out.getvalue())["task"]["worktree"])
        (rev_wt / "src" / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        subprocess.run(["git", "add", "src/app.py"], cwd=rev_wt, check=True, env=env_git)
        subprocess.run(["git", "commit", "-q", "-m", "change"], cwd=rev_wt, check=True, env=env_git)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli.main(["verify", rev_tid, "--project", "repo", "--db", str(db_path), "--state-out", str(state_path), "--config-path", str(cfg_path)])
        assert rc == 0, err.getvalue()

        rev_forms = [
            ("omitted", []),
            ("auto", ["--reviewer", "auto"]),
            ("claude", ["--reviewer", "claude"]),
            ("codex", ["--reviewer", "codex"]),
            ("alias-opus", ["--reviewer", "opus"]),
            ("alias-sonnet", ["--reviewer", "sonnet"]),
            ("alias-hydrogen", ["--reviewer", "hydrogen"]),
            ("custom", ["--reviewer", "mycustom"]),
            ("multi-provider", ["--reviewer", "aider"]),
        ]
        real_run = subprocess.run
        def fake_critic_subproc(command, *args, **kwargs):
            if command and command[0] == "git":
                return real_run(command, *args, **kwargs)
            return subprocess.CompletedProcess(command, 0, APPROVE_JSON, "")

        with mock.patch.object(ocx_critic.subprocess, "run", side_effect=fake_critic_subproc):
            for rf, rargs in (rev_forms if want("review") else []):
                for mf, margs in model_forms:
                    out, err = io.StringIO(), io.StringIO()
                    with sqlite3.connect(db_path) as conn:
                        conn.execute("DELETE FROM critic_reviews WHERE task_id = ?", (rev_tid,))
                        conn.execute("UPDATE tasks SET state = 'verifying', review_rounds = 0 WHERE task_id = ?", (rev_tid,))
                        conn.commit()
                    argv = [
                        "review", rev_tid, "--project", "repo", "--db", str(db_path), "--state-out", str(state_path),
                        "--config-path", str(cfg_path), "--allow-same-vendor", "--json",
                        *rargs, *margs,
                    ]
                    try:
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = cli.main(argv)
                        if rc == 0 and out.getvalue().strip():
                            data = json.loads(out.getvalue())
                            rev = data.get("review") or {}
                            results[f"review|{rf}|{mf}"] = [rev.get("reviewer"), rev.get("model")]
                        else:
                            results[f"review|{rf}|{mf}"] = ["ERR", f"rc={rc}: {norm_err(err.getvalue())}"]
                    except Exception as exc:
                        results[f"review|{rf}|{mf}"] = ["EXC", f"{type(exc).__name__}: {str(exc)[:140]}"]

    # 5. ROUTE (REAL suggest_route, no mock!)
    for tier in ((1, 2, 3) if want("route") else ()):
        for pf, pargs in (("no-prof", []), ("prof-cheap", ["--profile", "cheap"]), ("prof-standard", ["--profile", "standard"]), ("prof-frontier", ["--profile", "frontier"])):
            out, err = io.StringIO(), io.StringIO()
            argv = [
                "route", "--repo", str(repo), "--db", str(db_path), "--state-out", str(state_path),
                "--config-path", str(cfg_path), "--tier", str(tier), "--json", *pargs,
            ]
            try:
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    rc = cli.main(argv)
                if rc == 0:
                    data = json.loads(out.getvalue())
                    m = data.get("metrics") or {}
                    results[f"route|tier={tier}|{pf}"] = [
                        data.get("recommended"),
                        m.get("model"),
                        m.get("critic_harness"),
                        m.get("critic_model"),
                    ]
                else:
                    results[f"route|tier={tier}|{pf}"] = ["ERR", f"rc={rc}: {norm_err(err.getvalue())}"]
            except Exception as exc:
                results[f"route|tier={tier}|{pf}"] = ["EXC", f"{type(exc).__name__}: {str(exc)[:140]}"]

    # 6. MCP pitloop_dispatch(launch=True)
    mcp_db = data_dir / "mcp.db"
    mcp_state = data_dir / "mcp-state.json"
    launched_argvs = []
    def fake_mcp_runner(argv, **kw):
        launched_argvs.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout='{"pane_id": "p-7", "backend": "pool"}\n', stderr="")

    server = mcp_server.PitloopMcpServer(
        db_path=mcp_db, state_path=mcp_state, config_path=cfg_path,
        skills_dir=root / "no-skills",
        runner=fake_mcp_runner,
        pool_runner=lambda argv, **kw: subprocess.CompletedProcess(argv, 0, stdout="name status\n", stderr=""),
    )
    mcp_exec_forms = [
        ("omitted", None),
        ("auto", "auto"),
        ("claude", "claude"),
        ("codex", "codex"),
        ("alias-opus", "opus"),
        ("alias-sonnet", "sonnet"),
        ("alias-hydrogen", "hydrogen"),
        ("custom", "mycustom"),
        ("multi-provider", "aider"),
    ]
    mcp_model_forms = [
        ("omitted", None),
        ("mapped-claude", "claude-opus-5-5"),
        ("mapped-codex", "gpt-6.1-sol"),
        ("token-cheap", "cheap"),
        ("unmapped-id", "custom-model-v9"),
    ]
    with mock.patch.object(mcp_server, "suggest_route", side_effect=fake_route):
        d_counter = 0
        for ef, eval_ in (mcp_exec_forms if want("dispatch") else []):
            for mf, mval in mcp_model_forms:
                d_counter += 1
                launched_argvs.clear()
                args = {
                    "task_id": f"disp-{d_counter}",
                    "repo": str(repo),
                    "goal": "probe dispatch",
                    "allowed_paths": ["src/"],
                    "acceptance_cmd": f"{sys.executable} -c 'import sys; sys.exit(0)'",
                    "tier": 2,
                    "launch": True,
                }
                if eval_ is not None:
                    args["executor"] = eval_
                if mval is not None:
                    args["model"] = mval
                try:
                    res = server._tool_dispatch(args)
                    child = launched_argvs[-1] if launched_argvs else []
                    results[f"dispatch(launch=true)|{ef}|{mf}"] = [
                        res["task"]["executor"],
                        res["task"]["model"],
                        extract_flag(child, "--executor"),
                        extract_flag(child, "--model"),
                    ]
                except Exception as exc:
                    results[f"dispatch(launch=true)|{ef}|{mf}"] = ["ERR", f"{type(exc).__name__}: {str(exc)[:140]}"]

    # 7. MCP pitloop_gate (real run_critic_review; only critic_runner faked!)
    gate_tid = "gate-base"
    res = server._tool_dispatch({
        "task_id": gate_tid,
        "repo": str(repo),
        "goal": "probe gate",
        "allowed_paths": ["src/"],
        "acceptance_cmd": f"{sys.executable} -c 'import sys; sys.exit(0)'",
        "tier": 2,
        "executor": "codex",
        "launch": False,
    })
    gate_wt = Path(res["task"]["worktree"])
    (gate_wt / "src" / "app.py").write_text("VALUE = 3\n", encoding="utf-8")
    subprocess.run(["git", "add", "src/app.py"], cwd=gate_wt, check=True, env=env_git)
    subprocess.run(["git", "commit", "-q", "-m", "gate change"], cwd=gate_wt, check=True, env=env_git)

    server.critic_runner = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, APPROVE_JSON, "")
    server.critic_available_fn = lambda name: True
    for rf, rval in (mcp_exec_forms if want("gate") else []):
        for mf, mval in mcp_model_forms:
            with sqlite3.connect(mcp_db) as conn:
                conn.execute("DELETE FROM critic_reviews WHERE task_id = ?", (gate_tid,))
                conn.execute("UPDATE tasks SET state = 'running', review_rounds = 0 WHERE task_id = ?", (gate_tid,))
                conn.commit()
            gargs = {"task_id": gate_tid, "project": "repo", "run_review": True, "allow_same_vendor": True}
            if rval is not None:
                gargs["reviewer"] = rval
            if mval is not None:
                gargs["model"] = mval
            try:
                out = server._tool_gate(gargs)
                s2 = out.get("stage2") or {}
                results[f"gate|{rf}|{mf}"] = [s2.get("reviewer"), s2.get("model")]
            except Exception as exc:
                results[f"gate|{rf}|{mf}"] = ["ERR", f"{type(exc).__name__}: {str(exc)[:140]}"]

    print(json.dumps(results))

elif mode == "head_override_alias":
    results = {}
    override_specs = [
        ("ov=claude/none", ActiveOverride(executor="claude", updated_at=datetime.now(timezone.utc).isoformat())),
        ("ov=claude/sonnet", ActiveOverride(executor="claude", executor_model="claude-sonnet-5-5", updated_at=datetime.now(timezone.utc).isoformat())),
        ("ov=agy/none", ActiveOverride(executor="agy", updated_at=datetime.now(timezone.utc).isoformat())),
        ("ov=agy/flash", ActiveOverride(executor="agy", executor_model="gemini-4-flash", updated_at=datetime.now(timezone.utc).isoformat())),
        ("ov=codex/sol", ActiveOverride(executor="codex", executor_model="gpt-6.1-sol", updated_at=datetime.now(timezone.utc).isoformat())),
        ("ov=aider/gpt", ActiveOverride(executor="aider", executor_model="gpt-6.1-sol", updated_at=datetime.now(timezone.utc).isoformat())),
    ]
    alias_specs = [
        ("alias-opus", ["--executor", "opus"]),
        ("alias-sonnet", ["--executor", "sonnet"]),
        ("alias-haiku", ["--executor", "haiku"]),
        ("alias-hydrogen", ["--executor", "hydrogen"]),
    ]
    with mock.patch.object(cli, "suggest_route", side_effect=fake_route), \
         mock.patch.object(cli, "InPlaceBackend", FakeInPlace), \
         mock.patch.object(cli, "ExecutorPoolBackend", FakePool), \
         mock.patch.object(cli, "select_backend", return_value=FakeInPlace()), \
         mock.patch.object(cli, "resolve_pool_session", return_value=""), \
         mock.patch.object(cli, "resolve_pool_tab", return_value=""):
        override_path.unlink(missing_ok=True)
        for tid, s_args in (("ov-stored-claude", ["--executor", "claude", "--model", "claude-opus-5-5"]),
                            ("ov-stored-codex", ["--executor", "codex", "--model", "gpt-6.1-sol"])):
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = cli.main(["cut", tid, "--repo", str(repo), "--db", str(db_path), "--state-out", str(state_path),
                               "--config-path", str(cfg_path), "--goal", "probe", "--no-acceptance", "--json", *s_args])
            assert rc == 0, err.getvalue()

        c = 0
        for ov_label, ov in override_specs:
            save_active_override(ov, override_path)
            for af, aargs in alias_specs:
                for pf, pargs in profile_forms:
                    c += 1
                    tid = f"ovcut-{c}"
                    out, err = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                        rc = cli.main([
                            "cut", tid, "--repo", str(repo), "--db", str(db_path), "--state-out", str(state_path),
                            "--config-path", str(cfg_path), "--goal", "probe", "--no-acceptance", "--json",
                            *aargs, *pargs,
                        ])
                    data = json.loads(out.getvalue()) if rc == 0 else None
                    results[f"cut|{ov_label}|{af}|{pf}"] = [data["task"]["executor"], data["task"]["model"]] if data else ["ERR", norm_err(err.getvalue())]

                    for st_label, st_tid in (("stored=claude/opus", "ov-stored-claude"), ("stored=codex/sol", "ov-stored-codex")):
                        FakeInPlace.plans.clear()
                        out, err = io.StringIO(), io.StringIO()
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = cli.main([
                                "run", st_tid, "--project", "repo", "--db", str(db_path), "--state-out", str(state_path),
                                "--config-path", str(cfg_path), "--backend", "inplace", "--json",
                                *aargs, *pargs,
                            ])
                        results[f"run({st_label})|{ov_label}|{af}|{pf}"] = list(FakeInPlace.plans[-1]) if (rc == 0 and FakeInPlace.plans) else ["ERR", norm_err(err.getvalue())]

                        FakePool.argvs.clear()
                        out, err = io.StringIO(), io.StringIO()
                        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                            rc = cli.main([
                                "run", st_tid, "--project", "repo", "--db", str(db_path), "--state-out", str(state_path),
                                "--config-path", str(cfg_path), "--pool", "--json",
                                *aargs, *pargs,
                            ])
                        if rc == 0 and FakePool.argvs:
                            child = FakePool.argvs[-1]
                            results[f"run-pool({st_label})|{ov_label}|{af}|{pf}"] = [
                                extract_flag(child, "--executor"), extract_flag(child, "--model"),
                            ]
                        else:
                            results[f"run-pool({st_label})|{ov_label}|{af}|{pf}"] = ["ERR", norm_err(err.getvalue())]

    print(json.dumps(results))
'''


def _git_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    return {**(os.environ if base_env is None else base_env), "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


def _base_commit_available(sha: str = BASE_SHA, base_env: dict[str, str] | None = None) -> bool:
    """True when the commit object exists in REPO_ROOT's git history (false in a depth-1 CI clone)."""
    try:
        res = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "cat-file", "-e", f"{sha}^{{commit}}"],
            capture_output=True, check=False, env=_git_env(base_env),
        )
    except OSError:
        return False
    return res.returncode == 0


def _stale_keys(fresh_rows: dict, fixture_rows: dict) -> list[str]:
    """Keys whose fresh value differs from the committed fixture value, or that exist on one side only."""
    return sorted(k for k in set(fresh_rows) | set(fixture_rows) if fresh_rows.get(k) != fixture_rows.get(k))


def extract_archive(sha: str, dst: Path, base_env: dict[str, str] | None = None) -> None:
    """Extract a commit with git archive into dst (no worktree, no checkout, no gitconfig)."""
    tar_bytes = subprocess.run(
        ["git", "-C", str(REPO_ROOT), "archive", sha], capture_output=True, check=True, env=_git_env(base_env),
    ).stdout
    subprocess.run(["tar", "-x", "-C", str(dst)], input=tar_bytes, check=True)


PROBE_SHARDS = {
    "no_override": ("cut,stored0,review", "stored1,stored2", "stored3,stored4", "route,dispatch,gate"),
    "head_override_alias": ("all",),
}


def _run_probe_shard(src_dir: Path, mode: str, sections: str, base_env: dict[str, str] | None) -> dict:
    scratch = Path(tempfile.mkdtemp(prefix="v161-probe-scratch-"))
    try:
        drop = ("PYTHONPATH", "PITLOOP_PROFILE", "PITLOOP_ROLE", "OCX_ROLE")
        env = {k: v for k, v in (os.environ if base_env is None else base_env).items() if k not in drop}
        env["PROBE_TMP"] = str(scratch)
        env["PROBE_SECTIONS"] = sections
        proc = subprocess.run(
            [sys.executable, "-c", PROBE_RUNNER, str(src_dir), mode],
            capture_output=True, text=True, cwd=scratch, env=env,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"probe ({mode}:{sections}) failed rc={proc.returncode}\n{proc.stderr}\n{proc.stdout[-2000:]}")
        return json.loads(proc.stdout)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def run_probe(src_dir: Path, mode: str, base_env: dict[str, str] | None = None) -> dict:
    """Run the probe against the tree at src_dir in clean child processes; return all its rows.

    The probe's sections are independent, so they run as parallel shards whose rows are merged.
    """
    shards = PROBE_SHARDS[mode]
    with ThreadPoolExecutor(max_workers=len(shards)) as pool:
        parts = list(pool.map(lambda s: _run_probe_shard(src_dir, mode, s, base_env), shards))
    rows: dict = {}
    for part in parts:
        overlap = rows.keys() & part.keys()
        if overlap:
            raise RuntimeError(f"probe shards overlap: {sorted(overlap)[:3]}")
        rows.update(part)
    return dict(sorted(rows.items()))


def generate_base_rows(base_env: dict[str, str] | None = None) -> dict:
    """The no-override table of base 372cdda, regenerated fresh from git archive."""
    scratch = Path(tempfile.mkdtemp(prefix="v161-base-archive-"))
    try:
        extract_archive(BASE_SHA, scratch, base_env)
        return run_probe(scratch, "no_override", base_env)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def write_fixture(out_path: Path) -> None:
    rows = generate_base_rows()
    payload = {
        "base_sha": BASE_SHA,
        "generator_command": GENERATOR_COMMAND,
        "row_count": len(rows),
        "rows": rows,
    }
    out_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


if __name__ == "__main__" and "--generate-no-override-fixture" in sys.argv:
    _target = sys.argv[sys.argv.index("--generate-no-override-fixture") + 1]
    write_fixture(Path(_target))
    print(f"wrote {_target}")
    raise SystemExit(0)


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


_PROBE_POOL: ThreadPoolExecutor | None = None
_PROBES: dict = {}


def setUpModule() -> None:
    install_pitloop_shim_for_module()
    # The three characterization probes are subprocess-bound and slow (about two minutes). Start them
    # now, with a snapshot of the environment taken before any test patches it, so they overlap with
    # the rest of the suite instead of adding to it.
    global _PROBE_POOL
    snapshot = dict(os.environ)
    _PROBE_POOL = ThreadPoolExecutor(max_workers=3)
    # The fresh git-archive probe needs BASE_SHA in git history. A depth-1 CI clone lacks it, so the probe
    # runs only when the commit exists, or when PITLOOP_REQUIRE_BASE_ARCHIVE=1 demands it (fails closed).
    if _base_commit_available(BASE_SHA, snapshot) or os.environ.get("PITLOOP_REQUIRE_BASE_ARCHIVE") == "1":
        _PROBES["fresh"] = _PROBE_POOL.submit(generate_base_rows, snapshot)
    else:
        _PROBES["fresh"] = None
    _PROBES["head"] = _PROBE_POOL.submit(run_probe, REPO_ROOT, "no_override", snapshot)
    _PROBES["overrides"] = _PROBE_POOL.submit(run_probe, REPO_ROOT, "head_override_alias", snapshot)


def tearDownModule() -> None:
    if _PROBE_POOL is not None:
        _PROBE_POOL.shutdown(wait=True)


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


# ---- Round 3: code-generated base characterization (no-override scope) --------------------------

D1_REASON = "the stored model stays on the same tool only (merged 1a rule 3): a cross-tool harness switch drops it"
D2_REASON = "head honours every registered alias uniformly, not base's three hardcoded names"

# The 32 MP-approved deliberate differences from base 372cdda (dda42cd3 + fa419384), each with its
# exact expected head value. Every other no-override row must equal the base fixture.
DELIBERATE_EXCEPTIONS = {
    "run(stored=agy/flash)|alias-hydrogen|omitted|no-prof": ["agy","gemini-4-hydrogen-high"],
    "run(stored=agy/flash)|claude|omitted|no-prof": ["claude","claude-sonnet-5-5"],
    "run(stored=agy/flash)|codex|omitted|no-prof": ["codex","gpt-6.1-sol"],
    "run(stored=agy/flash)|custom|omitted|no-prof": ["mycustom","mycustom-1"],
    "run(stored=agy/flash)|multi-provider|omitted|no-prof": ["aider","sonnet"],
    "run(stored=aider/gpt)|alias-hydrogen|omitted|no-prof": ["agy","gemini-4-hydrogen-high"],
    "run(stored=aider/gpt)|claude|omitted|no-prof": ["claude","claude-sonnet-5-5"],
    "run(stored=aider/gpt)|custom|omitted|no-prof": ["mycustom","mycustom-1"],
    "run(stored=claude/opus)|alias-hydrogen|omitted|no-prof": ["agy","gemini-4-hydrogen-high"],
    "run(stored=claude/opus)|codex|omitted|no-prof": ["codex","gpt-6.1-sol"],
    "run(stored=claude/opus)|custom|omitted|no-prof": ["mycustom","mycustom-1"],
    "run(stored=claude/opus)|multi-provider|omitted|no-prof": ["aider","sonnet"],
    "run(stored=codex/sol)|alias-hydrogen|omitted|no-prof": ["agy","gemini-4-hydrogen-high"],
    "run(stored=codex/sol)|claude|omitted|no-prof": ["claude","claude-sonnet-5-5"],
    "run(stored=codex/sol)|custom|omitted|no-prof": ["mycustom","mycustom-1"],
    "run(stored=codex/sol)|multi-provider|omitted|no-prof": ["aider","sonnet"],
    "run-pool(stored=agy/flash)|alias-hydrogen|omitted|no-prof": ["agy","gemini-4-hydrogen-high"],
    "run-pool(stored=agy/flash)|claude|omitted|no-prof": ["claude","claude-sonnet-5-5"],
    "run-pool(stored=agy/flash)|codex|omitted|no-prof": ["codex","gpt-6.1-sol"],
    "run-pool(stored=agy/flash)|custom|omitted|no-prof": ["mycustom","mycustom-1"],
    "run-pool(stored=agy/flash)|multi-provider|omitted|no-prof": ["aider","sonnet"],
    "run-pool(stored=aider/gpt)|alias-hydrogen|omitted|no-prof": ["agy","gemini-4-hydrogen-high"],
    "run-pool(stored=aider/gpt)|claude|omitted|no-prof": ["claude","claude-sonnet-5-5"],
    "run-pool(stored=aider/gpt)|custom|omitted|no-prof": ["mycustom","mycustom-1"],
    "run-pool(stored=claude/opus)|alias-hydrogen|omitted|no-prof": ["agy","gemini-4-hydrogen-high"],
    "run-pool(stored=claude/opus)|codex|omitted|no-prof": ["codex","gpt-6.1-sol"],
    "run-pool(stored=claude/opus)|custom|omitted|no-prof": ["mycustom","mycustom-1"],
    "run-pool(stored=claude/opus)|multi-provider|omitted|no-prof": ["aider","sonnet"],
    "run-pool(stored=codex/sol)|alias-hydrogen|omitted|no-prof": ["agy","gemini-4-hydrogen-high"],
    "run-pool(stored=codex/sol)|claude|omitted|no-prof": ["claude","claude-sonnet-5-5"],
    "run-pool(stored=codex/sol)|custom|omitted|no-prof": ["mycustom","mycustom-1"],
    "run-pool(stored=codex/sol)|multi-provider|omitted|no-prof": ["aider","sonnet"],
}


def _spec_exception_keys() -> tuple[set[str], set[str]]:
    d1: set[str] = set()
    switches = {
        "claude/opus": ("codex", "custom", "multi-provider", "alias-hydrogen"),
        "codex/sol": ("claude", "custom", "multi-provider", "alias-hydrogen"),
        "agy/flash": ("claude", "codex", "custom", "multi-provider"),
        "aider/gpt": ("claude", "custom", "alias-hydrogen"),
    }
    for stored, targets in switches.items():
        for entry in ("run", "run-pool"):
            for target in targets:
                d1.add(f"{entry}(stored={stored})|{target}|omitted|no-prof")
    d2 = {f"{entry}(stored=agy/flash)|alias-hydrogen|omitted|no-prof" for entry in ("run", "run-pool")}
    return d1, d2


class NoOverrideCharacterizationTests(unittest.TestCase):
    """1,137 no-override rows across six entry points: head equals base except 32 annotated rows."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.fixture = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cls.fresh_rows = _PROBES["fresh"].result() if _PROBES["fresh"] is not None else None
        cls.head_rows = _PROBES["head"].result()
        cls.override_rows = _PROBES["overrides"].result()

    def test_fixture_integrity(self) -> None:
        self.assertEqual(self.fixture["base_sha"], BASE_SHA)
        self.assertEqual(self.fixture["row_count"], 1137)
        self.assertEqual(len(self.fixture["rows"]), 1137)
        self.assertEqual(list(self.fixture["rows"]), sorted(self.fixture["rows"]))
        self.assertEqual(self.fixture["generator_command"], GENERATOR_COMMAND)
        entries: dict[str, int] = {}
        for key in self.fixture["rows"]:
            entry = key.split("|", 1)[0]
            entries[entry] = entries.get(entry, 0) + 1
        self.assertEqual(entries["cut"], 90)
        self.assertEqual(entries["review"], 45)
        self.assertEqual(entries["route"], 12)
        self.assertEqual(entries["dispatch(launch=true)"], 45)
        self.assertEqual(entries["gate"], 45)
        self.assertEqual(sum(v for k, v in entries.items() if k.startswith("run(")), 450)
        self.assertEqual(sum(v for k, v in entries.items() if k.startswith("run-pool(")), 450)

    def test_fixture_matches_a_fresh_git_archive_of_base(self) -> None:
        if self.fresh_rows is not None:
            stale = _stale_keys(self.fresh_rows, self.fixture["rows"])
            self.assertEqual(stale, [], f"fixture is stale against git archive {BASE_SHA[:12]}")
            return
        # Depth-1 clone: BASE_SHA is absent, so git archive cannot run. Fail closed if it is in fact present.
        self.assertFalse(
            _base_commit_available(BASE_SHA),
            "BASE_SHA is present in git history but the fresh archive probe did not run",
        )
        self.assertEqual(self.fixture["base_sha"], BASE_SHA)
        self.assertEqual(self.fixture["row_count"], 1137)
        self.assertEqual(len(self.fixture["rows"]), 1137)

    def test_base_commit_available_detects_absent_and_present_commits(self) -> None:
        self.assertFalse(_base_commit_available("0" * 40))
        self.assertTrue(_base_commit_available("HEAD"))

    def test_freshness_comparison_reports_a_mutated_fixture_row_as_stale(self) -> None:
        rows = dict(self.fixture["rows"])
        self.assertEqual(_stale_keys(dict(rows), rows), [])
        key = sorted(rows)[len(rows) // 2]
        mutated = {**rows, key: f"{rows[key]}-mutated"}
        self.assertEqual(_stale_keys(rows, mutated), [key])
        dropped = {k: v for k, v in rows.items() if k != key}
        self.assertEqual(_stale_keys(rows, dropped), [key])

    def test_exception_table_matches_the_approved_spec(self) -> None:
        d1, d2 = _spec_exception_keys()
        self.assertEqual((len(d1), len(d2)), (30, 2))
        self.assertEqual(set(DELIBERATE_EXCEPTIONS), d1 | d2)
        self.assertEqual(len(DELIBERATE_EXCEPTIONS), 32)

    def test_no_override_head_equals_base_except_32_annotated_rows(self) -> None:
        base = self.fixture["rows"]
        self.assertEqual(set(self.head_rows), set(base))
        self.assertEqual(len(self.head_rows), 1137)
        d1, _d2 = _spec_exception_keys()
        unexpected = sorted(
            f"{k}: base={base[k]} head={self.head_rows[k]}"
            for k in base if base[k] != self.head_rows[k] and k not in DELIBERATE_EXCEPTIONS
        )
        self.assertEqual(unexpected, [], f"{len(unexpected)} unexpected no-override differences from base")
        for key, expected in DELIBERATE_EXCEPTIONS.items():
            reason = D1_REASON if key in d1 else D2_REASON
            self.assertNotEqual(base[key], self.head_rows[key], f"{key} should differ ({reason})")
            self.assertEqual(self.head_rows[key], expected, f"{key}: {reason}")

    def test_override_x_alias_x_profile_rows_are_pinned(self) -> None:
        self.assertEqual(len(OVERRIDE_ALIAS_PROFILE_PINS), 240)
        self.assertEqual(set(self.override_rows), set(OVERRIDE_ALIAS_PROFILE_PINS))
        regressions = sorted(
            f"{k}: pinned={OVERRIDE_ALIAS_PROFILE_PINS[k]} now={self.override_rows[k]}"
            for k in OVERRIDE_ALIAS_PROFILE_PINS if OVERRIDE_ALIAS_PROFILE_PINS[k] != self.override_rows[k]
        )
        self.assertEqual(regressions, [], f"{len(regressions)} / 240 override rows regressed vs {OVERRIDE_PIN_SHA[:8]}")


# 6 overrides x 4 aliases {opus, sonnet, haiku, hydrogen} x 2 profiles {no-prof, prof-cheap} across
# cut, run(claude/opus), run(codex/sol), run-pool(claude/opus), run-pool(codex/sol): 240 rows. They
# were generated by the probe's head_override_alias mode against 23394d06 (merged 1a rule 4 holds).
OVERRIDE_ALIAS_PROFILE_PINS = json.loads("""{
"cut|ov=agy/flash|alias-haiku|no-prof": ["agy","gemini-4-flash"],
"cut|ov=agy/flash|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"cut|ov=agy/flash|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"cut|ov=agy/flash|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"cut|ov=agy/flash|alias-opus|no-prof": ["agy","gemini-4-flash"],
"cut|ov=agy/flash|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"cut|ov=agy/flash|alias-sonnet|no-prof": ["agy","gemini-4-flash"],
"cut|ov=agy/flash|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"cut|ov=agy/none|alias-haiku|no-prof": ["agy",""],
"cut|ov=agy/none|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"cut|ov=agy/none|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"cut|ov=agy/none|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"cut|ov=agy/none|alias-opus|no-prof": ["agy",""],
"cut|ov=agy/none|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"cut|ov=agy/none|alias-sonnet|no-prof": ["agy",""],
"cut|ov=agy/none|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"cut|ov=aider/gpt|alias-haiku|no-prof": ["aider","gpt-6.1-sol"],
"cut|ov=aider/gpt|alias-haiku|prof-cheap": ["aider","gpt-6.1-sol"],
"cut|ov=aider/gpt|alias-hydrogen|no-prof": ["aider","gpt-6.1-sol"],
"cut|ov=aider/gpt|alias-hydrogen|prof-cheap": ["aider","gpt-6.1-sol"],
"cut|ov=aider/gpt|alias-opus|no-prof": ["aider","gpt-6.1-sol"],
"cut|ov=aider/gpt|alias-opus|prof-cheap": ["aider","gpt-6.1-sol"],
"cut|ov=aider/gpt|alias-sonnet|no-prof": ["aider","gpt-6.1-sol"],
"cut|ov=aider/gpt|alias-sonnet|prof-cheap": ["aider","gpt-6.1-sol"],
"cut|ov=claude/none|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"cut|ov=claude/none|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"cut|ov=claude/none|alias-hydrogen|no-prof": ["claude",""],
"cut|ov=claude/none|alias-hydrogen|prof-cheap": ["claude","claude-haiku-5-5"],
"cut|ov=claude/none|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"cut|ov=claude/none|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"cut|ov=claude/none|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"cut|ov=claude/none|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"cut|ov=claude/sonnet|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"cut|ov=claude/sonnet|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"cut|ov=claude/sonnet|alias-hydrogen|no-prof": ["claude","claude-sonnet-5-5"],
"cut|ov=claude/sonnet|alias-hydrogen|prof-cheap": ["claude","claude-sonnet-5-5"],
"cut|ov=claude/sonnet|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"cut|ov=claude/sonnet|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"cut|ov=claude/sonnet|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"cut|ov=claude/sonnet|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"cut|ov=codex/sol|alias-haiku|no-prof": ["codex","gpt-6.1-sol"],
"cut|ov=codex/sol|alias-haiku|prof-cheap": ["codex","gpt-6.1-sol"],
"cut|ov=codex/sol|alias-hydrogen|no-prof": ["codex","gpt-6.1-sol"],
"cut|ov=codex/sol|alias-hydrogen|prof-cheap": ["codex","gpt-6.1-sol"],
"cut|ov=codex/sol|alias-opus|no-prof": ["codex","gpt-6.1-sol"],
"cut|ov=codex/sol|alias-opus|prof-cheap": ["codex","gpt-6.1-sol"],
"cut|ov=codex/sol|alias-sonnet|no-prof": ["codex","gpt-6.1-sol"],
"cut|ov=codex/sol|alias-sonnet|prof-cheap": ["codex","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=agy/flash|alias-haiku|no-prof": ["agy","gemini-4-flash"],
"run(stored=claude/opus)|ov=agy/flash|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=claude/opus)|ov=agy/flash|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=claude/opus)|ov=agy/flash|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"run(stored=claude/opus)|ov=agy/flash|alias-opus|no-prof": ["agy","gemini-4-flash"],
"run(stored=claude/opus)|ov=agy/flash|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=claude/opus)|ov=agy/flash|alias-sonnet|no-prof": ["agy","gemini-4-flash"],
"run(stored=claude/opus)|ov=agy/flash|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=claude/opus)|ov=agy/none|alias-haiku|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=claude/opus)|ov=agy/none|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=claude/opus)|ov=agy/none|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=claude/opus)|ov=agy/none|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"run(stored=claude/opus)|ov=agy/none|alias-opus|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=claude/opus)|ov=agy/none|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=claude/opus)|ov=agy/none|alias-sonnet|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=claude/opus)|ov=agy/none|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=claude/opus)|ov=aider/gpt|alias-haiku|no-prof": ["aider","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=aider/gpt|alias-haiku|prof-cheap": ["aider","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=aider/gpt|alias-hydrogen|no-prof": ["aider","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=aider/gpt|alias-hydrogen|prof-cheap": ["aider","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=aider/gpt|alias-opus|no-prof": ["aider","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=aider/gpt|alias-opus|prof-cheap": ["aider","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=aider/gpt|alias-sonnet|no-prof": ["aider","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=aider/gpt|alias-sonnet|prof-cheap": ["aider","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=claude/none|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"run(stored=claude/opus)|ov=claude/none|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"run(stored=claude/opus)|ov=claude/none|alias-hydrogen|no-prof": ["claude","claude-opus-5-5"],
"run(stored=claude/opus)|ov=claude/none|alias-hydrogen|prof-cheap": ["claude","claude-haiku-5-5"],
"run(stored=claude/opus)|ov=claude/none|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"run(stored=claude/opus)|ov=claude/none|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"run(stored=claude/opus)|ov=claude/none|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"run(stored=claude/opus)|ov=claude/none|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"run(stored=claude/opus)|ov=claude/sonnet|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"run(stored=claude/opus)|ov=claude/sonnet|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"run(stored=claude/opus)|ov=claude/sonnet|alias-hydrogen|no-prof": ["claude","claude-sonnet-5-5"],
"run(stored=claude/opus)|ov=claude/sonnet|alias-hydrogen|prof-cheap": ["claude","claude-sonnet-5-5"],
"run(stored=claude/opus)|ov=claude/sonnet|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"run(stored=claude/opus)|ov=claude/sonnet|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"run(stored=claude/opus)|ov=claude/sonnet|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"run(stored=claude/opus)|ov=claude/sonnet|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"run(stored=claude/opus)|ov=codex/sol|alias-haiku|no-prof": ["codex","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=codex/sol|alias-haiku|prof-cheap": ["codex","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=codex/sol|alias-hydrogen|no-prof": ["codex","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=codex/sol|alias-hydrogen|prof-cheap": ["codex","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=codex/sol|alias-opus|no-prof": ["codex","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=codex/sol|alias-opus|prof-cheap": ["codex","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=codex/sol|alias-sonnet|no-prof": ["codex","gpt-6.1-sol"],
"run(stored=claude/opus)|ov=codex/sol|alias-sonnet|prof-cheap": ["codex","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=agy/flash|alias-haiku|no-prof": ["agy","gemini-4-flash"],
"run(stored=codex/sol)|ov=agy/flash|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=codex/sol)|ov=agy/flash|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=codex/sol)|ov=agy/flash|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"run(stored=codex/sol)|ov=agy/flash|alias-opus|no-prof": ["agy","gemini-4-flash"],
"run(stored=codex/sol)|ov=agy/flash|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=codex/sol)|ov=agy/flash|alias-sonnet|no-prof": ["agy","gemini-4-flash"],
"run(stored=codex/sol)|ov=agy/flash|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=codex/sol)|ov=agy/none|alias-haiku|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=codex/sol)|ov=agy/none|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=codex/sol)|ov=agy/none|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=codex/sol)|ov=agy/none|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"run(stored=codex/sol)|ov=agy/none|alias-opus|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=codex/sol)|ov=agy/none|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=codex/sol)|ov=agy/none|alias-sonnet|no-prof": ["agy","gemini-4-hydrogen-high"],
"run(stored=codex/sol)|ov=agy/none|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"run(stored=codex/sol)|ov=aider/gpt|alias-haiku|no-prof": ["aider","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=aider/gpt|alias-haiku|prof-cheap": ["aider","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=aider/gpt|alias-hydrogen|no-prof": ["aider","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=aider/gpt|alias-hydrogen|prof-cheap": ["aider","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=aider/gpt|alias-opus|no-prof": ["aider","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=aider/gpt|alias-opus|prof-cheap": ["aider","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=aider/gpt|alias-sonnet|no-prof": ["aider","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=aider/gpt|alias-sonnet|prof-cheap": ["aider","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=claude/none|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"run(stored=codex/sol)|ov=claude/none|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"run(stored=codex/sol)|ov=claude/none|alias-hydrogen|no-prof": ["claude","claude-sonnet-5-5"],
"run(stored=codex/sol)|ov=claude/none|alias-hydrogen|prof-cheap": ["claude","claude-haiku-5-5"],
"run(stored=codex/sol)|ov=claude/none|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"run(stored=codex/sol)|ov=claude/none|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"run(stored=codex/sol)|ov=claude/none|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"run(stored=codex/sol)|ov=claude/none|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"run(stored=codex/sol)|ov=claude/sonnet|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"run(stored=codex/sol)|ov=claude/sonnet|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"run(stored=codex/sol)|ov=claude/sonnet|alias-hydrogen|no-prof": ["claude","claude-sonnet-5-5"],
"run(stored=codex/sol)|ov=claude/sonnet|alias-hydrogen|prof-cheap": ["claude","claude-sonnet-5-5"],
"run(stored=codex/sol)|ov=claude/sonnet|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"run(stored=codex/sol)|ov=claude/sonnet|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"run(stored=codex/sol)|ov=claude/sonnet|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"run(stored=codex/sol)|ov=claude/sonnet|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"run(stored=codex/sol)|ov=codex/sol|alias-haiku|no-prof": ["codex","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=codex/sol|alias-haiku|prof-cheap": ["codex","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=codex/sol|alias-hydrogen|no-prof": ["codex","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=codex/sol|alias-hydrogen|prof-cheap": ["codex","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=codex/sol|alias-opus|no-prof": ["codex","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=codex/sol|alias-opus|prof-cheap": ["codex","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=codex/sol|alias-sonnet|no-prof": ["codex","gpt-6.1-sol"],
"run(stored=codex/sol)|ov=codex/sol|alias-sonnet|prof-cheap": ["codex","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=agy/flash|alias-haiku|no-prof": ["agy","gemini-4-flash"],
"run-pool(stored=claude/opus)|ov=agy/flash|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=claude/opus)|ov=agy/flash|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=claude/opus)|ov=agy/flash|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=claude/opus)|ov=agy/flash|alias-opus|no-prof": ["agy","gemini-4-flash"],
"run-pool(stored=claude/opus)|ov=agy/flash|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=claude/opus)|ov=agy/flash|alias-sonnet|no-prof": ["agy","gemini-4-flash"],
"run-pool(stored=claude/opus)|ov=agy/flash|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=claude/opus)|ov=agy/none|alias-haiku|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=claude/opus)|ov=agy/none|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=claude/opus)|ov=agy/none|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=claude/opus)|ov=agy/none|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=claude/opus)|ov=agy/none|alias-opus|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=claude/opus)|ov=agy/none|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=claude/opus)|ov=agy/none|alias-sonnet|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=claude/opus)|ov=agy/none|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=claude/opus)|ov=aider/gpt|alias-haiku|no-prof": ["aider","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=aider/gpt|alias-haiku|prof-cheap": ["aider","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=aider/gpt|alias-hydrogen|no-prof": ["aider","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=aider/gpt|alias-hydrogen|prof-cheap": ["aider","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=aider/gpt|alias-opus|no-prof": ["aider","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=aider/gpt|alias-opus|prof-cheap": ["aider","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=aider/gpt|alias-sonnet|no-prof": ["aider","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=aider/gpt|alias-sonnet|prof-cheap": ["aider","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=claude/none|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"run-pool(stored=claude/opus)|ov=claude/none|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"run-pool(stored=claude/opus)|ov=claude/none|alias-hydrogen|no-prof": ["claude","claude-opus-5-5"],
"run-pool(stored=claude/opus)|ov=claude/none|alias-hydrogen|prof-cheap": ["claude","claude-haiku-5-5"],
"run-pool(stored=claude/opus)|ov=claude/none|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"run-pool(stored=claude/opus)|ov=claude/none|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"run-pool(stored=claude/opus)|ov=claude/none|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"run-pool(stored=claude/opus)|ov=claude/none|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"run-pool(stored=claude/opus)|ov=claude/sonnet|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"run-pool(stored=claude/opus)|ov=claude/sonnet|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"run-pool(stored=claude/opus)|ov=claude/sonnet|alias-hydrogen|no-prof": ["claude","claude-sonnet-5-5"],
"run-pool(stored=claude/opus)|ov=claude/sonnet|alias-hydrogen|prof-cheap": ["claude","claude-sonnet-5-5"],
"run-pool(stored=claude/opus)|ov=claude/sonnet|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"run-pool(stored=claude/opus)|ov=claude/sonnet|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"run-pool(stored=claude/opus)|ov=claude/sonnet|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"run-pool(stored=claude/opus)|ov=claude/sonnet|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"run-pool(stored=claude/opus)|ov=codex/sol|alias-haiku|no-prof": ["codex","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=codex/sol|alias-haiku|prof-cheap": ["codex","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=codex/sol|alias-hydrogen|no-prof": ["codex","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=codex/sol|alias-hydrogen|prof-cheap": ["codex","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=codex/sol|alias-opus|no-prof": ["codex","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=codex/sol|alias-opus|prof-cheap": ["codex","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=codex/sol|alias-sonnet|no-prof": ["codex","gpt-6.1-sol"],
"run-pool(stored=claude/opus)|ov=codex/sol|alias-sonnet|prof-cheap": ["codex","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=agy/flash|alias-haiku|no-prof": ["agy","gemini-4-flash"],
"run-pool(stored=codex/sol)|ov=agy/flash|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=codex/sol)|ov=agy/flash|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=codex/sol)|ov=agy/flash|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=codex/sol)|ov=agy/flash|alias-opus|no-prof": ["agy","gemini-4-flash"],
"run-pool(stored=codex/sol)|ov=agy/flash|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=codex/sol)|ov=agy/flash|alias-sonnet|no-prof": ["agy","gemini-4-flash"],
"run-pool(stored=codex/sol)|ov=agy/flash|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=codex/sol)|ov=agy/none|alias-haiku|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=codex/sol)|ov=agy/none|alias-haiku|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=codex/sol)|ov=agy/none|alias-hydrogen|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=codex/sol)|ov=agy/none|alias-hydrogen|prof-cheap": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=codex/sol)|ov=agy/none|alias-opus|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=codex/sol)|ov=agy/none|alias-opus|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=codex/sol)|ov=agy/none|alias-sonnet|no-prof": ["agy","gemini-4-hydrogen-high"],
"run-pool(stored=codex/sol)|ov=agy/none|alias-sonnet|prof-cheap": ["agy","gemini-4-flash"],
"run-pool(stored=codex/sol)|ov=aider/gpt|alias-haiku|no-prof": ["aider","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=aider/gpt|alias-haiku|prof-cheap": ["aider","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=aider/gpt|alias-hydrogen|no-prof": ["aider","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=aider/gpt|alias-hydrogen|prof-cheap": ["aider","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=aider/gpt|alias-opus|no-prof": ["aider","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=aider/gpt|alias-opus|prof-cheap": ["aider","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=aider/gpt|alias-sonnet|no-prof": ["aider","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=aider/gpt|alias-sonnet|prof-cheap": ["aider","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=claude/none|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"run-pool(stored=codex/sol)|ov=claude/none|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"run-pool(stored=codex/sol)|ov=claude/none|alias-hydrogen|no-prof": ["claude","claude-sonnet-5-5"],
"run-pool(stored=codex/sol)|ov=claude/none|alias-hydrogen|prof-cheap": ["claude","claude-haiku-5-5"],
"run-pool(stored=codex/sol)|ov=claude/none|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"run-pool(stored=codex/sol)|ov=claude/none|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"run-pool(stored=codex/sol)|ov=claude/none|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"run-pool(stored=codex/sol)|ov=claude/none|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"run-pool(stored=codex/sol)|ov=claude/sonnet|alias-haiku|no-prof": ["claude","claude-haiku-4-5"],
"run-pool(stored=codex/sol)|ov=claude/sonnet|alias-haiku|prof-cheap": ["claude","claude-haiku-4-5"],
"run-pool(stored=codex/sol)|ov=claude/sonnet|alias-hydrogen|no-prof": ["claude","claude-sonnet-5-5"],
"run-pool(stored=codex/sol)|ov=claude/sonnet|alias-hydrogen|prof-cheap": ["claude","claude-sonnet-5-5"],
"run-pool(stored=codex/sol)|ov=claude/sonnet|alias-opus|no-prof": ["claude","claude-opus-5-5"],
"run-pool(stored=codex/sol)|ov=claude/sonnet|alias-opus|prof-cheap": ["claude","claude-opus-5-5"],
"run-pool(stored=codex/sol)|ov=claude/sonnet|alias-sonnet|no-prof": ["claude","claude-sonnet-5-5"],
"run-pool(stored=codex/sol)|ov=claude/sonnet|alias-sonnet|prof-cheap": ["claude","claude-sonnet-5-5"],
"run-pool(stored=codex/sol)|ov=codex/sol|alias-haiku|no-prof": ["codex","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=codex/sol|alias-haiku|prof-cheap": ["codex","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=codex/sol|alias-hydrogen|no-prof": ["codex","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=codex/sol|alias-hydrogen|prof-cheap": ["codex","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=codex/sol|alias-opus|no-prof": ["codex","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=codex/sol|alias-opus|prof-cheap": ["codex","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=codex/sol|alias-sonnet|no-prof": ["codex","gpt-6.1-sol"],
"run-pool(stored=codex/sol)|ov=codex/sol|alias-sonnet|prof-cheap": ["codex","gpt-6.1-sol"]
}""")


if __name__ == "__main__":
    unittest.main()
