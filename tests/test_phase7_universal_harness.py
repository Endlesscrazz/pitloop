"""Phase 7 unit, security, and end-to-end tests across Modules 7A, 7B, 7C and all 20 R4 folds."""
from __future__ import annotations
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from ocx.adapters import AgyAdapter, CustomHarnessAdapter, get_adapter
from ocx.budgets import estimate_turn_cost_usd, resolve_model_rates
from ocx.cli import main as ocx_main
from ocx.config import load_config, save_config
from ocx.containers import ContainerBackend, build_unattended_harness_argv, ingest_container_runtime_usage
from ocx.contracts import build_contract
from ocx.critic import (
  build_critic_command,
  parse_critic_output,
  run_critic_review,
  save_critic_review,
  select_critic_family,
)
from ocx.doctor import run_harness_doctor
from ocx.evals import calibrate_critic, evaluate_harness_suite
from ocx.harness_sync import sync_harnesses
from ocx.router import suggest_route
from tests.test_outcomes import seed_strict_verification, seed_verified
from ocx.schema import ContainerSpec, CriticFinding, CriticReport, OcxConfig
from ocx.sandbox_browser import attach_sandbox_browser_note
from ocx.state_machine import TaskStateMachine
from ocx.tokens import sync_token_logs
from tests._isolation import IsolatedTestCase
from tests._pitloop_shim import install_pitloop_shim_for_module


def setUpModule() -> None:
    # CI has no installed `pitloop`; the launcher resolver needs a resolvable name (test-only shim).
    install_pitloop_shim_for_module()
def _encode_varint(val: int) -> bytes:
  out = bytearray()
  v = int(val)
  while True:
    b = v & 0x7F
    v >>= 7
    if v:
      out.append(b | 0x80)
    else:
      out.append(b)
      return bytes(out)
def _proto_varint(fnum: int, val: int) -> bytes:
  return _encode_varint((fnum << 3) | 0) + _encode_varint(val)
def _proto_bytes(fnum: int, data: bytes | str) -> bytes:
  raw = data.encode("utf-8") if isinstance(data, str) else data
  return _encode_varint((fnum << 3) | 2) + _encode_varint(len(raw)) + raw
def _make_step_meta_blob(sec: int, in_tok: int, out_tok: int, cache_tok: int, think_tok: int, grp: str = "grp-001") -> bytes:
  usage_msg = (
    _proto_varint(2, in_tok)
    + _proto_varint(3, out_tok)
    + _proto_varint(5, cache_tok)
    + _proto_varint(10, think_tok)
  )
  return (
    _proto_bytes(1, _proto_varint(1, sec))
    + _proto_bytes(9, usage_msg)
    + _proto_bytes(12, grp)
  )
def _build_synthetic_agy_db(
  db_path: Path,
  *,
  session_id: str,
  cwd: str,
  model: str,
  steps_usage: list[tuple[int, int, int, int, int, int]],
  wal_mode: bool = False,
) -> None:
  conn = sqlite3.connect(db_path)
  try:
    if wal_mode:
      conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE trajectory_metadata_blob (id TEXT PRIMARY KEY, data BLOB)")
    conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB, size INTEGER NOT NULL DEFAULT 0)")
    conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER NOT NULL, metadata BLOB)")
    tmeta_blob = (
      _proto_bytes(1, _proto_bytes(1, f"file://{cwd}"))
      + _proto_bytes(6, session_id)
      + _proto_bytes(7, f"file://{cwd}")
    )
    conn.execute("INSERT INTO trajectory_metadata_blob (id, data) VALUES ('main', ?)", (tmeta_blob,))
    gm_blob = _proto_bytes(3, _proto_bytes(28, model)) + _proto_bytes(4, "grp-001")
    conn.execute("INSERT INTO gen_metadata (idx, data, size) VALUES (1, ?, ?)", (gm_blob, len(gm_blob)))
    for step_idx, sec, in_tok, out_tok, cache_tok, think_tok in steps_usage:
      step_meta = _make_step_meta_blob(sec, in_tok, out_tok, cache_tok, think_tok)
      conn.execute("INSERT INTO steps (idx, step_type, metadata) VALUES (?, 15, ?)", (step_idx, step_meta))
    conn.commit()
  finally:
    conn.close()
def _realistic_guard_script() -> str:
  return (
    "#!/usr/bin/env python3\n"
    "import json, sys\n"
    "raw = sys.stdin.read()\n"
    "is_agy = '--harness' in sys.argv and sys.argv[sys.argv.index('--harness') + 1] == 'agy'\n"
    "is_codex = '--harness' in sys.argv and sys.argv[sys.argv.index('--harness') + 1] == 'codex'\n"
    "bad = ('reset --' + 'hard') in raw or 'doctor-probe-pkg' in raw\n"
    "if is_agy:\n"
    "    print(json.dumps({'decision': 'deny' if bad else 'allow', 'reason': 'blocked' if bad else ''}))\n"
    "elif is_codex:\n"
    "    if bad: print(json.dumps({'decision': 'block', 'reason': 'blocked'}))\n"
    "else:\n"
    "    if bad: print(json.dumps({'hookSpecificOutput': {'hookEventName': 'PreToolUse', 'permissionDecision': 'deny'}}))\n"
  )
EVICTED_OWNER_CASES = (
  ("running", "2026-12-03T11:00:00Z", True), ("archived", "2026-12-03T11:00:00Z", True),
  ("archived", "2026-12-03T10:00:00Z", True), ("archived", "2026-12-03T09:59:00Z", False),
)
def run_evicted_worker_cases(testcase, root, state_for=None) -> list[Path | None]:
  """Replay the evicted-headless-worker hook cases; return the state path used by each case.

  `state_for(index)` picks the case's state file. The default is `root / f"evicted-{index}.json"`.
  Returning None (the old behaviour) makes the hook fall back to `default_state_path()`, the live
  profile state.json; only the sentinel regression in test_test_isolation.py does that, on purpose.
  """
  from ocx.hooks import process_hook_stdin
  state_for = state_for or (lambda index: root / f"evicted-{index}.json")
  hook_env = {"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": "worker", "HERDR_PANE_ID": "w1:p1"}
  used: list[Path | None] = []
  for index, (owner_state, owner_ts, fenced) in enumerate(EVICTED_OWNER_CASES):
    with testcase.subTest(owner_state=owner_state, owner_ts=owner_ts):
      db, state = root / f"evicted-{index}.db", state_for(index)
      used.append(state)
      def fire(payload):
        return process_hook_stdin(json.dumps(payload), env=hook_env, db_path=db, state_path=state)
      with TaskStateMachine(db) as sm:
        for tid in ("worker", "owner"):
          sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(root), goal="Fence"))
        sm.transition_task("demo", "worker", "running", source="run", herdr_pane_id="w1:p1",
          now_iso="2026-12-03T10:00:00Z")
        sm.transition_task("demo", "owner", "running", source="run", herdr_pane_id="w1:p1", now_iso=owner_ts)
        if owner_state == "archived":
          sm.transition_task("demo", "owner", "archived", source="archive", now_iso=owner_ts)
        sm.transition_task("demo", "worker", "running", source="run", herdr_state="working")
        restarted = sm.get_task("demo", "worker")
        fire({"hook_event_name": "SessionEnd"})
        if fenced:
          testcase.assertEqual(sm.get_task("demo", "worker"), restarted)
        else:
          testcase.assertEqual(sm.get_task("demo", "worker").herdr_state, "closed")
  return used
class Phase7UniversalHarnessTests(IsolatedTestCase):
  def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
      code = ocx_main(argv)
    return code, out.getvalue(), err.getvalue()
  def test_module_7a_agy_adapter_custom_lifecycle_sandbox_critic_fallback_and_dockerfile(self) -> None:
    dockerfile_txt = (Path(__file__).resolve().parent.parent / "Dockerfile.worker").read_text(encoding="utf-8")
    self.assertIn("@google/gemini-cli", dockerfile_txt)
    self.assertIn("/usr/local/bin/agy", dockerfile_txt)
    for alias in ("agy", "antigravity", "hydrogen"):
      adapter = get_adapter(alias)
      self.assertIsInstance(adapter, AgyAdapter)
      self.assertEqual(adapter.kind, "agy")
    contract = build_contract(
      task_id="t-agy-1", project="demo-repo", repo_root="/tmp/demo-repo",
      goal="Implement parser", executor="antigravity", worktree="/tmp/demo-repo-wt",
    )
    self.assertEqual(contract.executor, "agy")
    r_plan = get_adapter("agy").build_launch_plan(contract, prompt_text="Build it", restricted=True)
    self.assertIn("--sandbox", r_plan.argv)
    self.assertIn("accept-edits", r_plan.argv)
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      repo = root / "cust-repo"
      repo.mkdir()
      subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
      subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
      subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
      (repo / "f.py").write_text("X = 1\n", encoding="utf-8")
      subprocess.run(["git", "-C", str(repo), "add", "f.py"], check=True)
      subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
      cfg_path = root / "config.json"
      no_sandbox_cfg = OcxConfig(
        harnesses={
          "nosb": {
            "family": "custom",
            "executable": "nosb-cli",
            "default_model": "m1",
            "argv_template": ["--model", "{model}", "{prompt}"],
          }
        }
      )
      no_sb_adapter = get_adapter("nosb", custom_harnesses=no_sandbox_cfg.harnesses)
      with self.assertRaisesRegex(ValueError, "restricted_argv_template"):
        no_sb_adapter.build_launch_plan(
          build_contract(task_id="t1", project="p", repo_root="/r", goal="g", executor="nosb", custom_harnesses=no_sandbox_cfg.harnesses),
          prompt_text="p", restricted=True,
        )
      full_cfg = OcxConfig(
        default_executor="opencode",
        harnesses={
          "opencode": {
            "family": "qwen",
            "executable": "opencode-cli",
            "default_model": "qwen-3-coder",
            "herdr_kind": "opencode",
            "aliases": ["qwen"],
            "auth_env_vars": ["QWEN_API_KEY"],
            "argv_template": ["--model", "{model}", "--dir", "{cwd}", "{prompt}"],
            "restricted_argv_template": ["--sandbox", "--model", "{model}", "--dir", "{cwd}", "{prompt}"],
            "critic_argv_template": ["review", "--json", "--model", "{model}"],
          }
        },
      )
      save_config(full_cfg, cfg_path)
      with patch.dict(os.environ, {"OCX_CONFIG_PATH": str(cfg_path)}):
        db, st = root / "ocx.db", root / "state.json"
        rc_cut, out_cut, err_cut = self._run_cli([
          "--db", str(db), "--state-out", str(st),
          "cut", "t-custom", "--repo", str(repo), "--goal", "custom lifecycle", "--executor", "qwen", "--json",
        ])
        self.assertEqual(rc_cut, 0, err_cut)
        self.assertEqual(json.loads(out_cut)["task"]["executor"], "opencode")
        rc_up, out_up, err_up = self._run_cli([
          "--db", str(db), "--state-out", str(st),
          "update", "t-custom", "--add-allow", "f.py", "--json",
        ])
        self.assertEqual(rc_up, 0, err_up)
        self.assertEqual(json.loads(out_up)["executor"], "opencode")
        loaded = load_config(cfg_path)
        c_adp = get_adapter("opencode", custom_harnesses=loaded.harnesses)
        c_rplan = c_adp.build_launch_plan(
          build_contract(task_id="t-custom", project="cust-repo", repo_root=str(repo), goal="g", executor="opencode", custom_harnesses=loaded.harnesses),
          prompt_text="fix", restricted=True,
        )
        self.assertEqual(c_rplan.argv[1], "--sandbox")
        cb_cust = ContainerBackend(
          ContainerSpec(image="ocx-worker:local"),
          auth_env={"QWEN_API_KEY": "qk-secret"},
          custom_harnesses=loaded.harnesses,
        )
        ef = cb_cust._prepare_harness_runtime_env_file(c_rplan)
        assert ef is not None
        try:
          self.assertIn("QWEN_API_KEY=qk-secret", ef.read_text(encoding="utf-8"))
        finally:
          ef.unlink(missing_ok=True)
        custom_critic_cmd = build_critic_command(
          "opencode", "qwen-3-coder", repo, "diff", use_stdin=True, custom_harnesses=loaded.harnesses
        )
        self.assertEqual(custom_critic_cmd, ["opencode-cli", "review", "--json", "--model", "qwen-3-coder"])
        with TaskStateMachine(db, st) as m:
          cl_task = m.create_task(build_contract(
            task_id="t-avail", project="cust-repo", repo_root=str(repo), goal="g", executor="claude"
          ))
          rep = run_critic_review(
            cl_task, base_sha="a", head_sha="b", diff_text="+x\n", round_num=1,
            available_fn=lambda exe: exe == "agy",
            runner=lambda cmd, **kw: subprocess.CompletedProcess(
              cmd, 0, stdout=json.dumps({"response": json.dumps({"verdict": "approve", "summary": "ok", "blockers": [], "notes": []})}), stderr=""
            ),
          )
          self.assertEqual(rep.reviewer, "agy")
          self.assertEqual(rep.verdict, "approve")
    self.assertEqual(resolve_model_rates("gemini-4-hydrogen-high"), (2.0, 2.0, 0.2, 10.0))
    self.assertGreater(estimate_turn_cost_usd("gemini-4-hydrogen-high", input_tokens=50_000, output_tokens=5_000), 0.0)
  def test_module_7b_spaces_unrelated_hooks_malformed_json_mcp_updates_and_strict_doctor(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      home = Path(tmp) / "User With Spaces"
      agents_dir = home / "Agent Rules"
      (agents_dir / "skills" / "cross-review").mkdir(parents=True)
      (agents_dir / "skills" / "cross-review" / "SKILL.md").write_text("# Skill\n", encoding="utf-8")
      (agents_dir / "AGENTS.md").write_text("# Canonical Contract\n", encoding="utf-8")
      hooks_dir = agents_dir / "hooks"
      hooks_dir.mkdir(parents=True)
      gd = hooks_dir / "guardrail_dispatch.py"
      gd.write_text(_realistic_guard_script(), encoding="utf-8")
      (hooks_dir / "ocx_hook_bridge.py").write_text("#!/usr/bin/env python3\nprint('{}')\n", encoding="utf-8")
      mcp_path = agents_dir / "mcp.json"
      mcp_path.write_text(json.dumps({
        "mcpServers": {
          "api-srv": {"type": "http", "url": "https://v1.example.invalid/mcp", "headers": {"X-Custom": "alpha"}},
          "env-srv": {"type": "stdio", "command": "/usr/bin/python3", "args": ["-c", "pass"], "env": {"API_TOKEN": "tok-1"}},
        }
      }), encoding="utf-8")
      (home / ".claude").mkdir(parents=True)
      (home / ".claude" / "settings.json").write_text(json.dumps({
        "hooks": {
          "PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo log-bash"}]},
            {"matcher": "Write|Edit", "hooks": [{"type": "command", "command": "echo log-write"}]},
          ]
        }
      }), encoding="utf-8")
      (home / ".codex").mkdir(parents=True)
      (home / ".codex" / "hooks.json").write_text(json.dumps({
        "hooks": {
          "PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo log-codex-bash"}]},
            {"matcher": "apply_patch", "hooks": [{"type": "command", "command": "echo log-codex-patch"}]},
          ]
        }
      }), encoding="utf-8")
      gem_hooks_file = home / ".gemini" / "config" / "hooks.json"
      gem_hooks_file.parent.mkdir(parents=True)
      gem_hooks_file.write_text("{corrupted json", encoding="utf-8")
      with self.assertRaisesRegex(ValueError, "malformed JSON"):
        sync_harnesses(home_dir=home, agents_dir=agents_dir)
      self.assertEqual(gem_hooks_file.read_text(encoding="utf-8"), "{corrupted json")
      gem_hooks_file.write_text(json.dumps({"herdr": {"PreInvocation": [{"type": "command", "command": "herdr"}]}}), encoding="utf-8")
      res1 = sync_harnesses(home_dir=home, agents_dir=agents_dir)
      self.assertGreater(res1["changed_count"], 0)
      cl_settings = (home / ".claude" / "settings.json").read_text(encoding="utf-8")
      self.assertIn("guardrail_dispatch.py", cl_settings)
      self.assertIn("'" + str(gd) + "'", cl_settings)
      cx_hooks = (home / ".codex" / "hooks.json").read_text(encoding="utf-8")
      self.assertEqual(cx_hooks.count("guardrail_dispatch.py"), 2)
      import tomllib as _tomllib
      cx_parsed = _tomllib.loads((home / ".codex" / "config.toml").read_text(encoding="utf-8"))
      self.assertEqual(cx_parsed["mcp_servers"]["api-srv"]["http_headers"], {"X-Custom": "alpha"})
      self.assertEqual(cx_parsed["mcp_servers"]["env-srv"]["env"], {"API_TOKEN": "tok-1"})
      doc1 = run_harness_doctor(
        home_dir=home, agents_dir=agents_dir,
        which_fn=lambda name: "/usr/bin/true" if name == "pitloop" else None,
      )
      self.assertTrue(doc1["healthy"], doc1["summary"])
      mcp_path.write_text(json.dumps({
        "mcpServers": {
          "api-srv": {"type": "http", "url": "https://v2.example.invalid/mcp", "headers": {"X-Custom": "beta"}},
          "env-srv": {"type": "stdio", "command": "/usr/bin/python3", "args": ["-c", "pass"], "env": {"API_TOKEN": "tok-2"}},
        }
      }), encoding="utf-8")
      doc_drift = run_harness_doctor(home_dir=home, agents_dir=agents_dir, which_fn=lambda name: '/usr/bin/true' if name == 'pitloop' else None)
      self.assertFalse(doc_drift["healthy"])
      self.assertFalse(doc_drift["harnesses"]["codex"]["mcp_parity_ok"])
      sync_harnesses(home_dir=home, agents_dir=agents_dir)
      doc_fixed = run_harness_doctor(home_dir=home, agents_dir=agents_dir, which_fn=lambda name: '/usr/bin/true' if name == 'pitloop' else None)
      self.assertTrue(doc_fixed["healthy"], doc_fixed["summary"])
      self.assertIn("https://v2.example.invalid/mcp", (home / ".codex" / "config.toml").read_text(encoding="utf-8"))
      self.assertIn("https://v2.example.invalid/mcp", (home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
      self.assertIn("https://v2.example.invalid/mcp", (home / ".claude.json").read_text(encoding="utf-8"))
      gd.write_text("#!/usr/bin/env python3\nimport json\nprint(json.dumps({'decision': 'allow'}))\n", encoding="utf-8")
      doc_weak = run_harness_doctor(home_dir=home, agents_dir=agents_dir, which_fn=lambda name: '/usr/bin/true' if name == 'pitloop' else None)
      self.assertFalse(doc_weak["healthy"])
      self.assertFalse(doc_weak["harnesses"]["agy"]["guardrail_probe_ok"])
  def test_module_7c_wal_unfinished_steps_gemini_replay_malformed_isolation_custom_route_and_sha_calibration(self) -> None:
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      db_path = root / "ocx.db"
      st_path = root / "state.json"
      gem_dir = root / "gemini_convs"
      gem_dir.mkdir(parents=True)
      conv_db = gem_dir / "wal-conv.db"
      _build_synthetic_agy_db(
        conv_db,
        session_id="sess-wal-1",
        cwd="/Users/dev/workspace/projects/alpha-service",
        model="gemini-4-hydrogen-high",
        steps_usage=[(1, 1764800000, 1000, 200, 0, 50)],
        wal_mode=True,
      )
      wconn = sqlite3.connect(conv_db)
      wconn.execute("PRAGMA journal_mode=WAL")
      wconn.execute("INSERT INTO steps (idx, step_type, metadata) VALUES (2, 15, NULL)")
      wconn.commit()
      sess_json = gem_dir / "session-replay.json"
      sess_json.write_text(json.dumps({
        "sessionId": "s-rep",
        "cwd": "/Users/dev/workspace/projects/alpha-service-worktrees/t-1",
        "messages": [
          {"id": "m1", "model": "gemini-2.5-pro", "tokens": {"input": 100, "output": 20, "thoughts": 30, "total": 150}},
          {"id": "m_bad", "model": "gemini-2.5-pro", "tokens": {"input": "not-a-number", "output": 10}},
        ],
      }), encoding="utf-8")
      with TaskStateMachine(db_path, st_path) as machine:
        s1 = sync_token_logs(
          machine.connection,
          claude_projects_dir=root / "no_cl",
          codex_sessions_dirs=[root / "no_cx"],
          gemini_dirs=[gem_dir],
          max_age_days=None,
        )
        self.assertEqual(s1["turns_upserted"], 2)
        self.assertEqual(s1["parse_errors"], 1)
        wconn.execute("UPDATE steps SET metadata = ? WHERE idx = 2", (_make_step_meta_blob(1764800030, 500, 100, 900, 25),))
        wconn.commit()
        wconn.close()
        sess_json.write_text(json.dumps({
          "sessionId": "s-rep",
          "cwd": "/Users/dev/workspace/projects/alpha-service-worktrees/t-1",
          "messages": [
            {"id": "m1", "model": "gemini-2.5-pro", "tokens": {"input": 100, "output": 20, "thoughts": 30, "total": 150}},
            {"id": "m2", "model": "gemini-2.5-pro", "tokens": {"input": 50, "output": 10, "thoughts": 0, "total": 60}},
          ],
        }), encoding="utf-8")
        s2 = sync_token_logs(
          machine.connection,
          claude_projects_dir=root / "no_cl",
          codex_sessions_dirs=[root / "no_cx"],
          gemini_dirs=[gem_dir],
          max_age_days=None,
        )
        self.assertEqual(s2["parse_errors"], 0)
        m1_tot = machine.connection.execute(
          "SELECT total_tokens FROM token_turns WHERE turn_key = 'agy:s-rep:m1'"
        ).fetchone()[0]
        self.assertEqual(m1_tot, 150, "Replay dropped reasoning/supplied total_tokens!")
        step2_tot = machine.connection.execute(
          "SELECT total_tokens FROM token_turns WHERE turn_key = 'agy:sess-wal-1:2'"
        ).fetchone()[0]
        self.assertEqual(step2_tot, 1500, "Previously unfinished WAL step was skipped!")
        cust_cfg = OcxConfig(
          harnesses={
            "opencode": {
              "family": "qwen",
              "executable": "opencode-cli",
              "default_model": "qwen-coder",
              "aliases": ["qwen"],
            }
          }
        )
        for i in range(6):
          ct = build_contract(
            task_id=f"to-{i}", project="alpha-service", repo_root="/r", goal="g",
            tier=2, executor="opencode", custom_harnesses=cust_cfg.harnesses,
          )
          machine.create_task(ct, custom_harnesses=cust_cfg.harnesses)
          machine.transition_task("alpha-service", f"to-{i}", "running", source="test")
          machine.transition_task("alpha-service", f"to-{i}", "ready_to_merge", source="test", review_rounds=1)
          machine.transition_task("alpha-service", f"to-{i}", "archived", source="queue")
          seed_verified(machine.connection, "alpha-service", f"to-{i}")
        for i in range(5):
          cc = build_contract(task_id=f"tc-{i}", project="alpha-service", repo_root="/r", goal="g", tier=2, executor="claude")
          machine.create_task(cc)
          machine.transition_task("alpha-service", f"tc-{i}", "running", source="test")
          machine.transition_task("alpha-service", f"tc-{i}", "failed", source="test", review_rounds=2)
        with self.assertRaises(ValueError):
          suggest_route(machine.connection, candidate_lanes=[], config=cust_cfg)
        rec_cust = suggest_route(
          machine.connection, project="alpha-service", tier=2,
          config=cust_cfg, candidate_lanes=["claude", "qwen"],
        )
        self.assertEqual(rec_cust.recommended, "opencode")
        self.assertEqual(rec_cust.metrics["opencode"]["n_runs"], 6)
        # The calibration probe below supplies its own review history.
        machine.connection.execute("DELETE FROM verifications WHERE project='alpha-service'")
        machine.connection.execute("DELETE FROM critic_reviews WHERE project='alpha-service'")
        machine.connection.commit()
        save_critic_review(machine.connection, CriticReport(
          "alpha-service", "to-0", 1, "codex", "gpt-6-astra", "b", "sha_ok", "approve", (), (), "ok1", 1.0, "2026-12-03T00:00:00Z"
        ))
        save_critic_review(machine.connection, CriticReport(
          "alpha-service", "to-0", 2, "agy", "gemini-4-hydrogen-high", "b", "sha_ok", "approve", (), (), "ok2", 1.0, "2026-12-03T00:01:00Z"
        ))
        save_critic_review(machine.connection, CriticReport(
          "alpha-service", "to-1", 1, "codex", "gpt-6-astra", "b", "sha_v1_buggy", "changes_requested",
          (CriticFinding("blocker", "bug", "d", "f.py", 1, None),), (), "needs fix", 1.0, "2026-12-03T00:02:00Z"
        ))
        save_critic_review(machine.connection, CriticReport(
          "alpha-service", "to-1", 2, "codex", "gpt-6-astra", "b", "sha_v2_clean", "approve", (), (), "fixed", 1.0, "2026-12-03T00:03:00Z"
        ))
        machine.connection.commit()
        unmerged = build_contract(task_id="t-unmerged", project="alpha-service", repo_root="/r", goal="g", tier=2, executor="claude")
        machine.create_task(unmerged)
        machine.transition_task("alpha-service", "t-unmerged", "running", source="test")
        machine.transition_task("alpha-service", "t-unmerged", "ready_to_merge", source="test", review_rounds=1)
        save_critic_review(machine.connection, CriticReport(
          "alpha-service", "t-unmerged", 1, "codex", "gpt-6-astra", "b", "sha_pending", "approve", (), (), "pending", 1.0, "2026-12-03T00:04:00Z"
        ))
        machine.connection.commit()
        cal = calibrate_critic(machine.connection, project="alpha-service")
        ov = cal["overall"]
        self.assertEqual((ov["tp_approved_merged"], ov["tn_blocked_failed"], ov["fp_approved_failed"], ov["fn_blocked_merged"]),
                (3, 1, 0, 0))
        self.assertEqual(ov["precision"], 1.0)
        self.assertEqual(ov["cohens_kappa"], 1.0)
        collide = build_contract(task_id="to-0", project="beta-service", repo_root="/r2", goal="g", tier=2, executor="opencode", custom_harnesses=cust_cfg.harnesses)
        machine.create_task(collide, custom_harnesses=cust_cfg.harnesses)
        machine.transition_task("beta-service", "to-0", "running", source="test")
        machine.transition_task("beta-service", "to-0", "failed", source="test")
        seed_strict_verification(machine.connection, "alpha-service", "to-0", head_sha="sha_ok")
        machine.connection.execute("UPDATE critic_reviews SET enforce_opposite_vendor=1 WHERE project='alpha-service' AND task_id='to-0'")
        machine.connection.commit()
        eval_rep = evaluate_harness_suite(
          machine.connection,
          {"tasks": [{"id": "to-0", "project": "alpha-service", "goal": "g", "tier": 2}]},
          harnesses=["qwen"],
          custom_harnesses=cust_cfg.harnesses,
        )
        self.assertEqual(eval_rep["scorecard"][0]["n_runs"], 1)
        self.assertEqual(eval_rep["scorecard"][0]["pass_rate"], 1.0)
  def test_r4_round2_all_15_astra_edge_cases(self) -> None:
    import tomllib as _tomllib
    from ocx.backends import HerdrBackend
    from ocx.containers import translate_container_argv
    from ocx.verifier import save_verification
    from ocx.schema import CheckResult, VerificationReport
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      repo = root / "cfg-path-repo"
      repo.mkdir()
      subprocess.run(["git", "-C", str(repo), "init", "-b", "main"], check=True, capture_output=True)
      subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
      subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
      (repo / "m.py").write_text("M = 1\n", encoding="utf-8")
      subprocess.run(["git", "-C", str(repo), "add", "m.py"], check=True)
      subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
      cfg_file = root / "explicit-only-config.json"
      custom_cfg = OcxConfig(
        harnesses={
          "gemini-local": {
            "family": "custom-local",
            "executable": "gem-local-bin",
            "default_model": "gl-1",
            "auth_env_vars": ["GL_SECRET_KEY"],
            "argv_template": ["--dir", "{cwd}", "{prompt}"],
            "critic_argv_template": ["check", "--prompt", "{prompt}"],
          },
          "worker-only": {
            "family": "other-fam",
            "executable": "worker-only-bin",
            "default_model": "wo-1",
          },
        }
      )
      save_config(custom_cfg, cfg_file)
      db, st = root / "r2.db", root / "r2-state.json"
      with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("OCX_CONFIG_PATH", None)
        rc1, out1, err1 = self._run_cli([
          "--db", str(db), "--state-out", str(st),
          "cut", "t-exp", "--repo", str(repo), "--goal", "test explicit cfg",
          "--executor", "gemini-local", "--config-path", str(cfg_file), "--json",
        ])
        self.assertEqual(rc1, 0, err1)
        rc2, out2, err2 = self._run_cli([
          "--db", str(db), "--state-out", str(st),
          "update", "t-exp", "--add-allow", "m.py", "--config-path", str(cfg_file), "--json",
        ])
        self.assertEqual(rc2, 0, err2)
        self.assertEqual(json.loads(out2)["executor"], "gemini-local")
        with TaskStateMachine(db, st) as sm:
          with self.assertRaisesRegex(ValueError, "registered harness"):
            sm.transition_task("cfg-path-repo", "t-exp", "running", source="test", executor="missing-agent")
      agy_plan = get_adapter("agy").build_launch_plan(
        build_contract(task_id="t-herdr", project="p", repo_root=str(repo), goal="g", executor="agy"),
        prompt_text="Line 1\nLine 2\nLine 3",
      )
      herdr_calls: list[list[str]] = []
      def spy_herdr(cmd: list[str], **kw):
        herdr_calls.append(list(cmd))
        if "create" in cmd or "split" in cmd:
          return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"result": {"root_pane": "w1:p9"}}), stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="{}", stderr="")
      hb = HerdrBackend(runner=subprocess.run, env={"HERDR_ENV": "1"})
      with patch.object(hb, "_run", side_effect=lambda c, p: spy_herdr(c)):
        hb.launch(agy_plan, task_id="t-herdr")
      agent_start_cmd = next(c for c in herdr_calls if c[:3][-2:] == ["agent", "start"] or "start" in c)
      self.assertNotIn("-i", agent_start_cmd)
      self.assertFalse(any(tok.startswith("--prompt-interactive") for tok in agent_start_cmd))
      cust_plan = get_adapter("gemini-local", custom_harnesses=custom_cfg.harnesses).build_launch_plan(
        build_contract(task_id="t-tr", project="p", repo_root=str(repo), goal="g", executor="gemini-local", worktree=str(repo), custom_harnesses=custom_cfg.harnesses),
        prompt_text="go",
      )
      self.assertEqual(translate_container_argv(cust_plan, "/workspace"), ("gem-local-bin", "--dir", "/workspace", "go"))
      agy_rplan = get_adapter("agy").build_launch_plan(
        build_contract(task_id="t-ar", project="p", repo_root=str(repo), goal="g", executor="agy", worktree=str(repo)),
        prompt_text="go", restricted=True,
      )
      agy_cargv = translate_container_argv(agy_rplan, "/workspace")
      self.assertNotIn("--sandbox", agy_cargv)
      self.assertIn("accept-edits", agy_cargv)
      chosen_fb = select_critic_family(
        "claude",
        custom_harnesses=custom_cfg.harnesses,
        available_fn=lambda exe: exe in ("worker-only-bin", "gem-local-bin"),
      )
      self.assertEqual(chosen_fb, "gemini-local", "Execution-only custom harness without critic_argv_template was chosen!")
      captured_critic: dict[str, object] = {}
      def spy_critic_run(cmd: list[str], **kw):
        captured_critic["cmd"] = list(cmd)
        captured_critic["env"] = dict(kw.get("env") or {})
        captured_critic["input"] = kw.get("input")
        return subprocess.CompletedProcess(
          cmd, 0, stdout=json.dumps({"verdict": "approve", "summary": "clean", "blockers": [], "notes": []}), stderr=""
        )
      with TaskStateMachine(db, st) as sm, patch.dict(os.environ, {"GL_SECRET_KEY": "gl-live-key", "AWS_SECRET_ACCESS_KEY": "scrub-me"}):
        t_cl = sm.create_task(build_contract(task_id="t-cr", project="p", repo_root=str(repo), goal="g", executor="claude"))
        rep = run_critic_review(
          t_cl, base_sha="a", head_sha="b", diff_text="+ok\n", round_num=1,
          reviewer="gemini-local", custom_harnesses=custom_cfg.harnesses, runner=spy_critic_run,
        )
        self.assertEqual(rep.verdict, "approve")
        self.assertEqual(captured_critic["cmd"][:3], ["gem-local-bin", "check", "--prompt"])
        self.assertEqual(len(captured_critic["cmd"]), 4, "Prompt value after --prompt was deleted!")
        self.assertEqual(captured_critic["env"]["GL_SECRET_KEY"], "gl-live-key")
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", captured_critic["env"])
      hdir = root / "sync-home"
      adir = hdir / ".agents"
      (adir / "hooks").mkdir(parents=True)
      (adir / "AGENTS.md").write_text("# Contract\n", encoding="utf-8")
      (adir / "hooks" / "guardrail_dispatch.py").write_text(_realistic_guard_script(), encoding="utf-8")
      (adir / "mcp.json").write_text(json.dumps({
        "mcpServers": {
          "demo": {"type": "stdio", "command": "/usr/bin/python3", "args": ["-c", "print('a\\nb')"], "env": {"K": "V"}}
        }
      }), encoding="utf-8")
      (hdir / ".codex").mkdir(parents=True)
      (hdir / ".codex" / "config.toml").write_text(
        "[mcp_servers.\"demo\"]\ncommand = \"old\"\nargs = []\n\n[mcp_servers.demo.env]\nOLD = \"1\"\n",
        encoding="utf-8",
      )
      (hdir / ".claude").mkdir(parents=True)
      (hdir / ".claude" / "settings.json").write_text(json.dumps({
        "hooks": {
          "PreToolUse": [{
            "matcher": "Write|Edit|MultiEdit",
            "hooks": [{"type": "command", "command": f"/usr/bin/python3 {adir / 'hooks/guardrail_dispatch.py'} --harness claude --only role-boundary"}],
          }]
        }
      }), encoding="utf-8")
      sync_harnesses(home_dir=hdir, agents_dir=adir)
      sync_harnesses(home_dir=hdir, agents_dir=adir)
      parsed_toml = _tomllib.loads((hdir / ".codex" / "config.toml").read_text(encoding="utf-8"))
      self.assertEqual(parsed_toml["mcp_servers"]["demo"]["args"], ["-c", "print('a\\nb')"])
      doc_good = run_harness_doctor(home_dir=hdir, agents_dir=adir, which_fn=lambda n: "/usr/bin/true" if n == "pitloop" else None)
      self.assertTrue(doc_good["healthy"], doc_good["summary"])
      (hdir / ".codex" / "hooks.json").write_text(json.dumps({
        "hooks": {
          "PreToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "/usr/bin/python3 /missing/guardrail_dispatch.py --harness codex"}]},
            {"matcher": "apply_patch", "hooks": [{"type": "command", "command": "/usr/bin/python3 /missing/guardrail_dispatch.py --harness codex --only role-boundary"}]},
          ],
          "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "/usr/bin/true"}]}],
        }
      }), encoding="utf-8")
      doc_broken_hook = run_harness_doctor(home_dir=hdir, agents_dir=adir, which_fn=lambda n: "/usr/bin/true" if n == "pitloop" else None)
      self.assertFalse(doc_broken_hook["healthy"])
      self.assertFalse(doc_broken_hook["harnesses"]["codex"]["guardrail_probe_ok"])
      g_logs = root / "glogs"
      g_logs.mkdir()
      s_same = g_logs / "session-samesize.json"
      s_same.write_text(json.dumps({
        "sessionId": "ss-1", "messages": [{"id": "1", "model": "gemini-4-hydrogen", "tokens": {"input": 150, "output": 50, "total": 200}}]
      }), encoding="utf-8")
      stream_f = g_logs / "agy-worker.jsonl"
      stream_f.write_text(json.dumps({
        "conversation_id": "st-1", "id": "turn-1", "cwd": "/Users/dev/projects/alpha-service-worktrees/w1",
        "model": "gemini-4-hydrogen-high",
        "usage": {"input_tokens": 400, "cached_tokens": 100, "output_tokens": 60, "thinking_tokens": 40, "total_tokens": 600},
      }) + "\n", encoding="utf-8")
      with TaskStateMachine(db, st) as sm:
        sync_token_logs(sm.connection, claude_projects_dir=root / "e1", codex_sessions_dirs=[root / "e2"], gemini_dirs=[g_logs], max_age_days=None)
        raw_before = s_same.read_bytes()
        s_same.write_text(json.dumps({
          "sessionId": "ss-1", "messages": [{"id": "1", "model": "gemini-4-hydrogen", "tokens": {"input": 250, "output": 50, "total": 300}}]
        }), encoding="utf-8")
        self.assertEqual(len(raw_before), len(s_same.read_bytes()))
        sync_token_logs(sm.connection, claude_projects_dir=root / "e1", codex_sessions_dirs=[root / "e2"], gemini_dirs=[g_logs], max_age_days=None)
        ss_tot = sm.connection.execute("SELECT total_tokens FROM token_turns WHERE turn_key = 'agy:ss-1:1'").fetchone()[0]
        st_tot = sm.connection.execute("SELECT total_tokens FROM token_turns WHERE turn_key = 'agy:st-1:turn-1'").fetchone()[0]
        self.assertEqual(ss_tot, 300)
        self.assertEqual(st_tot, 600)
        for idx in range(5):
          tc = sm.create_task(
            build_contract(task_id=f"gl-{idx}", project="p-cal", repo_root="/non-git", goal="g", tier=2, executor="gemini-local", custom_harnesses=custom_cfg.harnesses),
            custom_harnesses=custom_cfg.harnesses,
          )
          sm.transition_task("p-cal", f"gl-{idx}", "running", source="test")
          sm.transition_task("p-cal", f"gl-{idx}", "ready_to_merge", source="test", review_rounds=1)
          sm.transition_task("p-cal", f"gl-{idx}", "archived", source="queue")
          seed_verified(sm.connection, "p-cal", f"gl-{idx}")
        rec_gl = suggest_route(sm.connection, project="p-cal", tier=2, config=custom_cfg, candidate_lanes=["gemini-local", "claude"], min_parity_runs=0)
        self.assertEqual(rec_gl.recommended, "gemini-local")
        self.assertEqual(rec_gl.metrics["gemini-local"]["n_runs"], 5)
        sm.connection.execute("DELETE FROM verifications WHERE project='p-cal'")
        sm.connection.execute("DELETE FROM critic_reviews WHERE project='p-cal'")
        sm.connection.commit()
        save_verification(sm.connection, VerificationReport(
          project="p-cal", task_id="gl-0", base_sha="b", head_sha="sha_old",
          passed=True, checks=(), changed_files=(), secret_findings=(), scope_violations=(),
          duration_sec=0.1, created_at="2026-12-03T00:00:00Z",
        ))
        save_critic_review(sm.connection, CriticReport(
          "p-cal", "gl-0", 1, "codex", "gpt-6-astra", "b", "sha_new", "approve", (), (), "ok", 1.0, "2026-12-03T00:05:00Z"
        ))
        sm.connection.commit()
        t_fail_arch = sm.create_task(build_contract(task_id="gl-fail-dismissed", project="p-cal", repo_root="/non-git", goal="g", tier=2, executor="claude"))
        sm.transition_task("p-cal", "gl-fail-dismissed", "running", source="test")
        sm.transition_task("p-cal", "gl-fail-dismissed", "failed", source="test")
        sm.transition_task("p-cal", "gl-fail-dismissed", "archived", source="dismiss")
        save_critic_review(sm.connection, CriticReport(
          "p-cal", "gl-fail-dismissed", 1, "codex", "gpt-6-astra", "b", "sha_bad", "approve", (), (), "bad approve", 1.0, "2026-12-03T00:06:00Z"
        ))
        sm.connection.commit()
        cal2 = calibrate_critic(sm.connection, project="p-cal")
        self.assertEqual(cal2["overall"]["tp_approved_merged"], 1)
        self.assertEqual(cal2["overall"]["fp_approved_failed"], 1)
  def test_r4_round3_all_11_astra_edge_cases(self) -> None:
    import hashlib
    import tomllib
    from ocx.autofix import AutoFixResult
    from ocx.backends import HerdrBackend
    from ocx.budgets import evaluate_task_budget
    from ocx.router import _history
    from ocx.schema import BudgetSpec, LaunchPlan, ManagedTask, VerificationReport
    from ocx.verifier import save_verification
    def archive_task(
      sm: TaskStateMachine, task_id: str, *,
      repo_root: str = "/nonexistent/checkout", source: str = "queue",
      branch: str | None = None, base_sha: str | None = None,
    ) -> None:
      sm.create_task(build_contract(
        task_id=task_id, project="alpha-service", repo_root=repo_root,
        goal="Check terminal outcome", branch=branch, base_sha=base_sha,
      ))
      sm.transition_task("alpha-service", task_id, "running", source="test")
      sm.transition_task("alpha-service", task_id, "ready_to_merge", source="test", review_rounds=1)
      sm.transition_task("alpha-service", task_id, "archived", source=source)
    def approve(sm: TaskStateMachine, task_id: str, head_sha: str, *, round_num: int = 1) -> None:
      save_critic_review(sm.connection, CriticReport(
        project="alpha-service", task_id=task_id, round_num=round_num,
        reviewer="codex", model="gpt-6-astra", base_sha="base", head_sha=head_sha,
        verdict="approve", blockers=(), notes=(), summary="Clean candidate",
        duration_sec=0.1, created_at="2026-12-03T10:05:00Z",
      ))
      sm.connection.commit()
    def seed_home(home: Path, servers: dict[str, dict[str, object]]) -> Path:
      agents = home / ".agents"
      (agents / "hooks").mkdir(parents=True)
      (agents / "AGENTS.md").write_text("# Shared contract\n", encoding="utf-8")
      (agents / "hooks" / "guardrail_dispatch.py").write_text(_realistic_guard_script(), encoding="utf-8")
      (agents / "mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
      return agents
    def doctor(home: Path, agents: Path) -> dict:
      return run_harness_doctor(
        home_dir=home, agents_dir=agents,
        which_fn=lambda name: "/usr/bin/true" if name == "pitloop" else None,
      )
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      with self.subTest(finding=1, case="restricted agy host repair"):
        raw_argv = ["agy", "--model", "gemini-4-hydrogen-high", "fix"]
        host_argv = build_unattended_harness_argv("agy", raw_argv, workdir="/tmp/w", restricted=True)
        self.assertIn("--sandbox", host_argv)
        mode_idx = host_argv.index("--mode")
        self.assertEqual(host_argv[mode_idx:mode_idx + 2], ["--mode", "accept-edits"])
        container_argv = build_unattended_harness_argv(
          "agy", raw_argv, workdir="/tmp/w", restricted=True, in_container=True,
        )
        self.assertNotIn("--sandbox", container_argv)
        mode_idx = container_argv.index("--mode")
        self.assertEqual(container_argv[mode_idx:mode_idx + 2], ["--mode", "accept-edits"])
        db, state = root / "repair.db", root / "repair-state.json"
        cfg_path = root / "repair-config.json"
        save_config(OcxConfig(), cfg_path)
        repair_dir = root / "repair-worktree"
        repair_dir.mkdir()
        with TaskStateMachine(db, state) as sm:
          sm.create_task(build_contract(
            task_id="t-repair", project="alpha-service", repo_root=str(repair_dir),
            worktree=str(repair_dir), goal="Fix parser", executor="agy",
          ))
        def dispatch_once(
          machine: TaskStateMachine, task: ManagedTask, *, repair_dispatcher, **kwargs,
        ) -> AutoFixResult:
          self.assertEqual(repair_dispatcher(task, "fix", 1), 0)
          return AutoFixResult(task.project, task.task_id, True, 1, "ready_to_merge", None, "Repaired")
        for restricted in (True, False):
          with self.subTest(restricted=restricted), patch(
            "ocx.cli.run_autofix_loop", side_effect=dispatch_once,
          ) as loop, patch("ocx.cli.run_guarded_host_repair", return_value=0) as repair:
            args = [
              "--db", str(db), "--state-out", str(state), "autofix", "t-repair",
              "--config-path", str(cfg_path), "--json",
            ]
            if restricted:
              args.append("--restricted")
            code, output, err = self._run_cli(args)
            self.assertEqual(code, 0, err)
            self.assertTrue(json.loads(output)["passed"])
            loop.assert_called_once()
            repair.assert_called_once()
            self.assertEqual("--sandbox" in repair.call_args.args[0], restricted)
            self.assertEqual(repair.call_args.kwargs["cwd"], repair_dir)
      with self.subTest(finding=2, case="pruned merged and unmerged branches"):
        repo = root / "demo-repo"
        repo.mkdir()
        self.assertFalse((repo / ".git").exists())
        def git(*args: str) -> str:
          result = subprocess.run([
            "git", "-C", str(repo), "-c", "user.name=Test",
            "-c", "user.email=test@example.invalid", "-c", "commit.gpgsign=false",
            "-c", "core.hooksPath=/dev/null", *args,
          ], check=True, capture_output=True, text=True)
          return result.stdout.strip()
        git("init", "-b", "main")
        self.assertEqual(Path(git("rev-parse", "--show-toplevel")), repo.resolve())
        (repo / "base.py").write_text("BASE = 1\n", encoding="utf-8")
        git("add", "base.py")
        git("commit", "-m", "Initial base")
        base_sha = git("rev-parse", "HEAD")
        git("checkout", "-b", "ocx/t-merged")
        (repo / "candidate.py").write_text("VALUE = 2\n", encoding="utf-8")
        git("add", "candidate.py")
        git("commit", "-m", "Merged candidate")
        cand_sha = git("rev-parse", "HEAD")
        self.assertNotEqual(cand_sha, base_sha)
        git("checkout", "main")
        git("merge", "--no-ff", "ocx/t-merged", "-m", "Merge candidate")
        git("merge-base", "--is-ancestor", cand_sha, "main")
        (repo / ".git" / "refs" / "heads" / "ocx" / "t-merged").unlink()
        with TaskStateMachine(root / "pruned.db") as sm:
          archive_task(
            sm, "t-merged", repo_root=str(repo), source="archive_done",
            branch="ocx/t-merged", base_sha=base_sha,
          )
          approve(sm, "t-merged", cand_sha)
          merged = calibrate_critic(sm.connection, project="alpha-service")["overall"]
          self.assertEqual(merged["tp_approved_merged"], 1)
          self.assertEqual(merged["fp_approved_failed"], 0)
          git("checkout", "-b", "ocx/t-unmerged-del")
          (repo / "unmerged.py").write_text("PENDING = 1\n", encoding="utf-8")
          git("add", "unmerged.py")
          git("commit", "-m", "Unmerged candidate")
          unmerged_sha = git("rev-parse", "HEAD")
          git("checkout", "main")
          (repo / ".git" / "refs" / "heads" / "ocx" / "t-unmerged-del").unlink()
          ancestry = subprocess.run(
            ["git", "-C", str(repo), "merge-base", "--is-ancestor", unmerged_sha, "main"],
            capture_output=True,
          )
          self.assertEqual(ancestry.returncode, 1)
          archive_task(
            sm, "t-unmerged-del", repo_root=str(repo), source="archive_done",
            branch="ocx/t-unmerged-del", base_sha=base_sha,
          )
          approve(sm, "t-unmerged-del", unmerged_sha)
          self.assertEqual(calibrate_critic(sm.connection, project="alpha-service")["overall"], merged)
          self.assertEqual(merged["n_tasks"], 1)
      with self.subTest(finding=3, case="missing checkout requires merge evidence"):
        self.assertFalse(Path("/nonexistent/checkout").exists())
        with TaskStateMachine(root / "missing-repo.db") as sm:
          archive_task(sm, "t-missing", source="archive_done")
          approve(sm, "t-missing", "sha_missing")
          missing = calibrate_critic(sm.connection)["overall"]
          self.assertEqual(missing["tp_approved_merged"], 0)
          self.assertEqual(missing["n_tasks"], 0)
          archive_task(sm, "t-queued", source="queue")
          approve(sm, "t-queued", "sha_queued")
          queued = calibrate_critic(sm.connection)["overall"]
          self.assertEqual(queued["tp_approved_merged"], 1)
          self.assertEqual(queued["n_tasks"], 1)
      with self.subTest(finding=4, case="review time and timezone ordering"):
        with TaskStateMachine(root / "chronology.db") as sm:
          archive_task(sm, "t-chronology")
          approve(sm, "t-chronology", "sha_v2", round_num=2)
          save_critic_review(sm.connection, CriticReport(
            project="alpha-service", task_id="t-chronology", round_num=1,
            reviewer="codex", model="gpt-6-astra", base_sha="base", head_sha="sha_v1",
            verdict="changes_requested",
            blockers=(CriticFinding("blocker", "Bug", "Fix parser", "parser.py", 1, None),),
            notes=(), summary="Needs repair", duration_sec=0.1, created_at="2026-12-03T10:00:00Z",
          ))
          save_verification(sm.connection, VerificationReport(
            project="alpha-service", task_id="t-chronology", base_sha="base", head_sha="sha_v1",
            passed=True, checks=(), changed_files=(), secret_findings=(), scope_violations=(),
            duration_sec=0.1, created_at="2026-12-03T11:02:00+01:00",
          ))
          sm.connection.commit()
          counts = calibrate_critic(sm.connection)["overall"]
          self.assertEqual(tuple(counts[k] for k in (
            "tp_approved_merged", "tn_blocked_failed", "fp_approved_failed", "fn_blocked_merged",
          )), (1, 1, 0, 0))
          self.assertEqual(counts["precision"], 1.0)
      with self.subTest(finding=5, case="dismissed failures remain failed"):
        with TaskStateMachine(root / "dismissed.db") as sm:
          sm.create_task(build_contract(
            task_id="t-dismissed", project="alpha-service", repo_root="/nonexistent/checkout",
            goal="Check dismissed failure", executor="claude",
          ))
          sm.transition_task("alpha-service", "t-dismissed", "running", source="test")
          sm.transition_task("alpha-service", "t-dismissed", "failed", source="test")
          sm.transition_task("alpha-service", "t-dismissed", "archived", source="dismiss")
          score = evaluate_harness_suite(sm.connection, harnesses=["claude"])["scorecard"][0]
          self.assertEqual((score["n_runs"], score["pass_rate"], score["first_pass_rate"]), (1, 0.0, None))
          route = suggest_route(sm.connection, candidate_lanes=["claude"], min_parity_runs=0)
          self.assertEqual(route.metrics["claude"]["n_runs"], 1)
          self.assertEqual(route.metrics["claude"]["success_rate"], 0.0)
          history = _history(sm.connection, tier=2)
          self.assertEqual(len(history), 1)
          self.assertIs(history[0]["success"], False)
          archive_task(sm, "t-success")
          seed_verified(sm.connection, "alpha-service", "t-success")
          suite = {"tasks": [{"id": "t-success", "project": "alpha-service", "goal": "Check success", "tier": 2}]}
          success = evaluate_harness_suite(sm.connection, suite, harnesses=["claude"])["scorecard"][0]
          self.assertEqual((success["n_runs"], success["pass_rate"], success["first_pass_rate"]), (1, 1.0, 1.0))
          route = suggest_route(sm.connection, candidate_lanes=["claude"], min_parity_runs=0)
          self.assertEqual(route.metrics["claude"]["success_rate"], 0.5)
      with self.subTest(finding=6, case="nested agents TOML and atomic precheck"):
        home = root / "toml-home"
        servers = {"demo": {"type": "stdio", "command": "/usr/bin/true", "args": []}}
        agents = seed_home(home, servers)
        codex_dir = home / ".codex"
        codex_dir.mkdir()
        toml_path = codex_dir / "config.toml"
        toml_path.write_text('[[agents]]\nname = "worker"\n[agents.options]\ntimeout = 30\n', encoding="utf-8")
        sync_harnesses(home_dir=home, agents_dir=agents, mcp_servers=servers)
        doc = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        self.assertEqual(doc["agents"], [{"name": "worker", "options": {"timeout": 30}}])
        self.assertEqual(doc["mcp_servers"]["demo"]["command"], "/usr/bin/true")
        settings = home / ".claude" / "settings.json"
        settings.write_text('{"sentinel": "keep", "hooks": {}}\n', encoding="utf-8")
        before = settings.read_bytes()
        gemini_mcp = home / ".gemini" / "config" / "mcp_config.json"
        gemini_mcp.write_text("{malformed JSON", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "malformed JSON"):
          sync_harnesses(home_dir=home, agents_dir=agents, mcp_servers=servers)
        self.assertEqual(settings.read_bytes(), before)
        self.assertEqual(gemini_mcp.read_text(encoding="utf-8"), "{malformed JSON")
        gemini_mcp.write_text("{}", encoding="utf-8")
        sync_harnesses(home_dir=home, agents_dir=agents, mcp_servers=servers)
        self.assertNotEqual(settings.read_bytes(), before)
        self.assertEqual(json.loads(settings.read_text(encoding="utf-8"))["sentinel"], "keep")
      with self.subTest(finding=7, case="Gemini projectHash and incremental init context"):
        repo_root = root / "projects" / "alpha-service"
        wt_dir = repo_root / ".claude" / "worktrees" / "t-gem-attr"
        wt_dir.mkdir(parents=True)
        project_hash = hashlib.sha256(str(wt_dir).encode()).hexdigest()
        gem_dir = root / "gemini-logs"
        gem_dir.mkdir()
        (gem_dir / "session-1.json").write_text(json.dumps({
          "sessionId": "gem-session-1", "projectHash": project_hash,
          "startTime": "2026-12-03T10:00:00Z", "lastUpdated": "2026-12-03T10:01:00Z",
          "messages": [{
            "id": "msg-1", "type": "gemini", "model": "gemini-2.5-pro",
            "timestamp": "2026-12-03T10:01:00Z",
            "tokens": {"input": 100, "output": 20, "cached": 0, "thoughts": 0, "total": 120},
          }],
        }), encoding="utf-8")
        db = root / "attribution.db"
        sync_args = dict(
          claude_projects_dir=root / "no-claude", codex_sessions_dirs=[root / "no-codex"],
          gemini_dirs=[gem_dir], max_age_days=None,
        )
        with TaskStateMachine(db) as sm:
          sm.create_task(build_contract(
            task_id="t-gem-attr", project="alpha-service", repo_root=str(repo_root),
            worktree=str(wt_dir), goal="Attribute Gemini usage", executor="agy",
          ))
          first = sync_token_logs(sm.connection, **sync_args)
          self.assertEqual((first["turns_upserted"], first["parse_errors"]), (1, 0))
          row = sm.connection.execute(
            "SELECT project, task_id, role FROM token_turns WHERE session_id = 'gem-session-1'",
          ).fetchone()
          self.assertEqual(tuple(row), ("alpha-service", "t-gem-attr", "executor"))
          stream = gem_dir / project_hash / "stream.jsonl"
          stream.parent.mkdir()
          stream.write_text(json.dumps({
            "type": "init", "session_id": "gem-stream-99", "model": "gemini-2.5-pro",
          }) + "\n", encoding="utf-8")
          init_only = sync_token_logs(sm.connection, **sync_args)
          self.assertEqual((init_only["turns_upserted"], init_only["parse_errors"]), (0, 0))
          self.assertEqual(sm.connection.execute("SELECT COUNT(*) FROM token_turns").fetchone()[0], 1)
        with stream.open("a", encoding="utf-8") as f:
          f.write(json.dumps({
            "type": "result", "status": "success",
            "stats": {"input_tokens": 100, "output_tokens": 20, "cached": 0, "total_tokens": 120},
          }) + "\n")
        with TaskStateMachine(db) as sm:
          result = sync_token_logs(sm.connection, **sync_args)
          self.assertEqual((result["turns_upserted"], result["parse_errors"]), (1, 0))
          row = sm.connection.execute(
            "SELECT session_id, model, project, task_id, role, total_tokens FROM token_turns "
            "WHERE session_id = 'gem-stream-99'",
          ).fetchone()
          self.assertIsNotNone(row)
          self.assertEqual(tuple(row), (
            "gem-stream-99", "gemini-2.5-pro", "alpha-service", "t-gem-attr", "executor", 120,
          ))
          replay = sync_token_logs(sm.connection, **sync_args)
          self.assertEqual(replay["turns_upserted"], 0)
          self.assertEqual(sm.connection.execute("SELECT COUNT(*) FROM token_turns").fetchone()[0], 2)
      with self.subTest(finding=8, case="Gemini thinking cost without double counting"):
        logs = root / "budget-logs"
        logs.mkdir()
        budget_repo = root / "budget-workspace" / "projects" / "alpha-service"
        budget_wt = budget_repo / ".claude" / "worktrees" / "t-budget-ingested"
        budget_wt.mkdir(parents=True)
        (logs / "session-budget.json").write_text(json.dumps({
          "sessionId": "budget-session", "cwd": str(budget_wt),
          "messages": [{
            "id": "turn-1", "model": "gemini-4-hydrogen-high",
            "tokens": {"input": 100, "output": 20, "thoughts": 100000, "total": 100120},
          }],
        }), encoding="utf-8")
        with TaskStateMachine(root / "budgets.db") as sm:
          for task_id in ("t-budget-ingested", "t-budget-direct"):
            sm.create_task(build_contract(
              task_id=task_id, project="alpha-service", repo_root=str(budget_repo),
              goal="Price thinking tokens", executor="agy",
            ))
          usage = sync_token_logs(
            sm.connection, claude_projects_dir=root / "no-claude",
            codex_sessions_dirs=[root / "no-codex"], gemini_dirs=[logs], max_age_days=None,
          )
          self.assertEqual((usage["turns_upserted"], usage["parse_errors"]), (1, 0))
          counts = sm.connection.execute(
            "SELECT input_tokens, output_tokens, reasoning_tokens, total_tokens FROM token_turns",
          ).fetchone()
          self.assertEqual(tuple(counts), (100, 100020, 100000, 100120))
          sm.connection.execute(
            "INSERT INTO token_turns (turn_key, harness, session_id, ts, project, task_id, role, model, "
            "input_tokens, output_tokens, reasoning_tokens, total_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("agy:direct:1", "agy", "direct", "2026-12-03T10:00:00Z", "alpha-service", "t-budget-direct",
            "executor", "gemini-4-hydrogen-high", 100, 20, 100000, 100120),
          )
          sm.connection.commit()
          for task_id in ("t-budget-ingested", "t-budget-direct"):
            with self.subTest(task_id=task_id):
              capped = evaluate_task_budget(
                sm.connection, "alpha-service", task_id,
                spec=BudgetSpec(enabled=True, max_total_tokens=500000, max_cost_usd=0.50),
              )
              self.assertEqual(capped.total_tokens, 100120)
              self.assertEqual(capped.estimated_cost_usd, 1.0004)
              self.assertIs(capped.within_budget, False)
              allowed = evaluate_task_budget(
                sm.connection, "alpha-service", task_id,
                spec=BudgetSpec(enabled=True, max_total_tokens=500000, max_cost_usd=2.00),
              )
              self.assertEqual(allowed.estimated_cost_usd, 1.0004)
              self.assertEqual(allowed.total_tokens, 100120)
              self.assertIs(allowed.within_budget, True)
      with self.subTest(finding=9, case="no-op write hook fails Doctor"):
        home = root / "write-hook-home"
        agents = seed_home(home, {})
        sync_harnesses(home_dir=home, agents_dir=agents)
        healthy = doctor(home, agents)
        self.assertTrue(healthy["healthy"], healthy["checks"])
        hook_path = home / ".codex" / "hooks.json"
        original = hook_path.read_bytes()
        hooks = json.loads(original)
        pre_hooks = hooks["hooks"]["PreToolUse"]
        write_hooks = [entry for entry in pre_hooks if "apply_patch" in entry["matcher"]]
        self.assertEqual(len(write_hooks), 1)
        shell_hooks = [entry for entry in pre_hooks if "Bash" in entry["matcher"]]
        self.assertTrue(shell_hooks)
        shell_before = json.dumps(shell_hooks, sort_keys=True)
        guard_path = agents / "hooks" / "guardrail_dispatch.py"
        guard_before = guard_path.read_bytes()
        for hook in write_hooks[0]["hooks"]:
          hook["command"] = "/usr/bin/true"
        hook_path.write_text(json.dumps(hooks), encoding="utf-8")
        self.assertEqual(json.dumps(shell_hooks, sort_keys=True), shell_before)
        self.assertEqual(guard_path.read_bytes(), guard_before)
        broken = doctor(home, agents)
        self.assertFalse(broken["healthy"])
        self.assertTrue(broken["harnesses"]["codex"]["hooks_ok"])
        self.assertFalse(broken["harnesses"]["codex"]["guardrail_probe_ok"])
        hook_path.write_bytes(original)
        restored = doctor(home, agents)
        self.assertTrue(restored["healthy"], restored["checks"])
      with self.subTest(finding=10, case="MCP bearer token and empty-map drift"):
        home = root / "mcp-drift-home"
        servers = {
          "api-srv": {"type": "http", "url": "https://example.invalid/mcp",
                "bearer_token_env_var": "TOK_NEW", "headers": {}},
          "env-srv": {"type": "stdio", "command": "/usr/bin/true", "args": [], "env": {}},
        }
        agents = seed_home(home, servers)
        sync_harnesses(home_dir=home, agents_dir=agents)
        healthy = doctor(home, agents)
        self.assertTrue(healthy["healthy"], healthy["checks"])
        config_path = home / ".codex" / "config.toml"
        canonical_toml = config_path.read_text(encoding="utf-8")
        canonical_doc = tomllib.loads(canonical_toml)
        self.assertEqual(canonical_doc["mcp_servers"]["api-srv"]["bearer_token_env_var"], "TOK_NEW")
        mutations = {
          "bearer_token_env_var": canonical_toml.replace('"TOK_NEW"', '"TOK_OLD"'),
          "http_headers": canonical_toml + '\n[mcp_servers.api-srv.http_headers]\nX-Stale = "old"\n',
          "env": canonical_toml + '\n[mcp_servers.env-srv.env]\nSTALE_ENV = "old"\n',
        }
        for field, raw in mutations.items():
          with self.subTest(field=field):
            self.assertNotEqual(tomllib.loads(raw), canonical_doc)
            config_path.write_text(raw, encoding="utf-8")
            drifted = doctor(home, agents)
            self.assertFalse(drifted["healthy"])
            self.assertFalse(drifted["harnesses"]["codex"]["mcp_parity_ok"])
            mcp_check = next(c for c in drifted["checks"] if c["harness"] == "codex" and c["check"] == "mcp_parity")
            self.assertIs(mcp_check["passed"], False)
            self.assertTrue(drifted["harnesses"]["claude"]["passed"])
            self.assertTrue(drifted["harnesses"]["agy"]["passed"])
            sync_harnesses(home_dir=home, agents_dir=agents)
            self.assertEqual(tomllib.loads(config_path.read_text(encoding="utf-8")), canonical_doc)
            restored = doctor(home, agents)
            self.assertTrue(restored["healthy"], restored["checks"])
      with self.subTest(finding=11, case="Herdr multiline prompt flag splitting"):
        for flags in (("--model", "m"), ("--sandbox",)):
          for prompt in ("line1\nline2", "short"):
            with self.subTest(flags=flags, prompt=prompt):
              plan = LaunchPlan(
                executor="agy", model="m", argv=("agy", *flags, "--prompt", prompt),
                env={}, cwd=str(root), herdr_kind="agy", herdr_args=(*flags, "--prompt", prompt),
              )
              calls: list[list[str]] = []
              def run_herdr(command: list[str], current: LaunchPlan) -> subprocess.CompletedProcess[str]:
                calls.append(list(command))
                stdout = json.dumps({"result": {"root_pane": "w1:p9"}}) if "create" in command else "{}"
                return subprocess.CompletedProcess(command, 0, stdout=stdout, stderr="")
              backend = HerdrBackend(runner=subprocess.run, env={"HERDR_ENV": "1"})
              with patch.object(HerdrBackend, "_run", side_effect=run_herdr):
                handle = backend.launch(plan, task_id="t-herdr-flags")
              self.assertEqual(handle.pane_id, "w1:p9")
              start = next(cmd for cmd in calls if cmd[1:3] == ["agent", "start"])
              start_args = tuple(start[start.index("--") + 1:])
              deliveries = [cmd for cmd in calls if cmd[1:3] == ["agent", "prompt"]]
              if "\n" in prompt:
                self.assertEqual(start_args, flags)
                self.assertNotIn("--prompt", start_args)
                self.assertEqual(len(deliveries), 1)
                self.assertEqual(deliveries[0][-1], prompt)
              else:
                self.assertEqual(start_args, (*flags, "--prompt", prompt))
                self.assertEqual(deliveries, [])
  def test_r4_round4_all_7_astra_edge_cases(self) -> None:
    import codecs
    import hashlib
    from http.server import BaseHTTPRequestHandler, HTTPServer
    import shlex
    import sys
    import threading
    from ocx.budgets import evaluate_task_budget
    from ocx.containers import translate_container_argv
    from ocx.harnesses import build_registry, parse_custom_harnesses
    from ocx.schema import BudgetSpec
    def seed_home(home: Path) -> Path:
      agents = home / ".agents"
      (agents / "hooks").mkdir(parents=True)
      (agents / "AGENTS.md").write_text("# Shared contract\n", encoding="utf-8")
      (agents / "hooks" / "guardrail_dispatch.py").write_text(_realistic_guard_script(), encoding="utf-8")
      (agents / "hooks" / "ocx_hook_bridge.py").write_text("print('{}')\n", encoding="utf-8")
      return agents
    def doctor(home: Path, agents: Path, *, live_mcp: bool = False) -> dict:
      return run_harness_doctor(
        home_dir=home, agents_dir=agents, harnesses=("claude",), live_mcp=live_mcp,
        which_fn=lambda name: "/usr/bin/true" if name == "pitloop" else None,
      )
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      with self.subTest(finding=1, case="partial Claude write coverage"):
        home = root / "partial-hooks-home"
        agents = seed_home(home)
        guard = f"{shlex.quote(sys.executable)} {shlex.quote(str(agents / 'hooks' / 'guardrail_dispatch.py'))}"
        partial = [
          {"matcher": "Write", "hooks": [{"type": "command", "command": guard + " --harness claude"}]},
          {"matcher": "Bash", "hooks": [{
            "type": "command", "command": guard + " --harness claude --only role-boundary",
          }]},
        ]
        settings_path = home / ".claude" / "settings.json"
        settings_path.parent.mkdir()
        settings_path.write_text(json.dumps({"hooks": {"PreToolUse": partial}}), encoding="utf-8")
        self.assertFalse(any("Edit" in entry["matcher"].split("|") for entry in partial))
        sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("claude",))
        original = settings_path.read_bytes()
        settings = json.loads(original)
        pre = settings["hooks"]["PreToolUse"]
        self.assertEqual(pre[:2], partial)
        write_guards = [entry for entry in pre if entry["matcher"] == "Write|Edit|MultiEdit"]
        self.assertEqual(len(write_guards), 1)
        self.assertIn("guardrail_dispatch.py", write_guards[0]["hooks"][0]["command"])
        self.assertIn("--only role-boundary", write_guards[0]["hooks"][0]["command"])
        healthy = doctor(home, agents)
        self.assertTrue(healthy["healthy"], healthy["checks"])
        write_guards[0]["matcher"] = "Write|MultiEdit"
        settings_path.write_text(json.dumps(settings), encoding="utf-8")
        broken = doctor(home, agents)
        self.assertFalse(broken["harnesses"]["claude"]["hooks_ok"])
        self.assertFalse(broken["healthy"])
        settings_path.write_bytes(original)
        restored = doctor(home, agents)
        self.assertTrue(restored["harnesses"]["claude"]["hooks_ok"])
        self.assertTrue(restored["healthy"], restored["checks"])
      with self.subTest(finding=2, case="additive agy hook sync"):
        home = root / "additive-hooks-home"
        agents = seed_home(home)
        hooks_path = home / ".gemini" / "config" / "hooks.json"
        hooks_path.parent.mkdir(parents=True)
        user_pre = [
          {"matcher": "write_file", "hooks": [{
            "type": "command", "command": f"python3 {agents / 'hooks' / 'guardrail_dispatch.py'} --harness agy",
          }]},
          {"matcher": "run_command", "hooks": [{
            "type": "command", "command": "echo user-security-check", "timeout": 7,
          }]},
        ]
        user_stop = [{"hooks": [{"type": "command", "command": "echo user-stop", "timeout": 3}]}]
        user_end = [{"hooks": [{"type": "command", "command": "echo user-session-end"}]}]
        hooks_path.write_text(json.dumps({"user-guards": {
          "PreToolUse": user_pre, "Stop": user_stop, "SessionEnd": user_end,
        }}), encoding="utf-8")
        result = sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("agy",))
        self.assertGreater(result["changed_count"], 0)
        synced = json.loads(hooks_path.read_text(encoding="utf-8"))
        section = synced["user-guards"]
        self.assertEqual(section["PreToolUse"][:2], user_pre)
        self.assertEqual(section["Stop"][:1], user_stop)
        self.assertEqual(section["SessionEnd"], user_end)
        full_guard = [entry for entry in section["PreToolUse"] if entry["matcher"] == (
          "run_command|write_file|edit_file|write_to_file|replace_file_content|multi_replace_file_content"
        )]
        self.assertEqual(len(full_guard), 1)
        self.assertIn("guardrail_dispatch.py", full_guard[0]["hooks"][0]["command"])
        self.assertIn("--harness agy", full_guard[0]["hooks"][0]["command"])
        ocx_stop = [hook for entry in section["Stop"] for hook in entry["hooks"]
              if "ocx_hook_bridge.py" in hook["command"]]
        self.assertEqual(len(ocx_stop), 1)
        self.assertIn("--harness agy --event Stop", ocx_stop[0]["command"])
        again = sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("agy",))
        self.assertEqual(again["changed_count"], 0)
        self.assertEqual(json.loads(hooks_path.read_text(encoding="utf-8")), synced)
      with self.subTest(finding=3, case="container wrapper preserves prompt flags"):
        dockerfile = Path(__file__).resolve().parent.parent / "Dockerfile.worker"
        wrapper_line = next(line for line in dockerfile.read_text(encoding="utf-8").splitlines()
                  if line.startswith("RUN printf ") and "> /usr/local/bin/agy" in line)
        script = codecs.decode(shlex.split(wrapper_line)[2], "unicode_escape")
        bin_dir = root / "wrapper-bin"
        bin_dir.mkdir()
        wrapper = bin_dir / "agy"
        wrapper.write_text(script, encoding="utf-8")
        wrapper.chmod(0o755)
        gemini = bin_dir / "gemini"
        gemini.write_text(
          f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n", encoding="utf-8",
        )
        gemini.chmod(0o755)
        contract = build_contract(
          task_id="t-prompt", project="alpha-service", repo_root=str(root),
          worktree=str(root), goal="Fix parser", executor="agy",
        )
        for prompt in ("- Fix parser", "Fix parser"):
          with self.subTest(prompt=prompt):
            plan = get_adapter("agy").build_launch_plan(contract, prompt_text=prompt)
            argv = translate_container_argv(plan)
            self.assertEqual(argv[0], "agy")
            executed = subprocess.run(
              [str(wrapper), *argv[1:]], capture_output=True, text=True, timeout=10,
              env={**os.environ, "HOME": str(root / ".ocx-runtime-home"), "PATH": f"{bin_dir}{os.pathsep}{Path(sys.executable).parent}{os.pathsep}{os.defpath}"},
            )
            self.assertEqual(executed.returncode, 0, executed.stderr)
            received = json.loads(executed.stdout)
            self.assertEqual([arg for arg in received if arg.startswith("--prompt=")], [f"--prompt={prompt}"])
            self.assertNotIn(prompt, received)
            self.assertNotIn("--prompt", received)
      with self.subTest(finding=4, case="Gemini replay refreshes attribution"):
        logs = root / "replay-logs"
        logs.mkdir()
        repo = root / "workspace" / "projects" / "alpha-service"
        worktree = repo / ".claude" / "worktrees" / "t-replay"
        project_hash = hashlib.sha256(str(worktree).encode("utf-8")).hexdigest()
        session = logs / "session-replay.json"
        payload = {
          "sessionId": "replay-session", "cwd": None, "projectHash": project_hash,
          "messages": [{"id": "turn-1", "model": "gemini-unknown",
                 "tokens": {"input": 100, "output": 20, "total": 120}}],
        }
        session.write_text(json.dumps(payload), encoding="utf-8")
        sync_args = dict(
          claude_projects_dir=root / "no-claude", codex_sessions_dirs=[root / "no-codex"],
          gemini_dirs=[logs], max_age_days=None,
        )
        with TaskStateMachine(root / "replay.db", root / "replay-state.json") as sm:
          first = sync_token_logs(sm.connection, **sync_args)
          self.assertEqual((first["turns_upserted"], first["parse_errors"]), (1, 0))
          query = "SELECT cwd, project, task_id, role, model, total_tokens FROM token_turns WHERE turn_key = ?"
          key = ("agy:replay-session:turn-1",)
          self.assertEqual(tuple(sm.connection.execute(query, key).fetchone()), (
            None, None, None, "planner", "gemini-unknown", 120,
          ))
          self.assertEqual(evaluate_task_budget(sm.connection, "alpha-service", "t-replay").total_tokens, 0)
          worktree.mkdir(parents=True)
          sm.create_task(build_contract(
            task_id="t-replay", project="alpha-service", repo_root=str(repo),
            worktree=str(worktree), goal="Resolve replay attribution", executor="agy",
          ))
          payload["messages"][0]["model"] = "gemini-2.5-pro"
          session.write_text(json.dumps(payload), encoding="utf-8")
          replay = sync_token_logs(sm.connection, **sync_args)
          self.assertEqual((replay["turns_upserted"], replay["parse_errors"]), (1, 0))
          self.assertEqual(tuple(sm.connection.execute(query, key).fetchone()), (
            str(worktree), "alpha-service", "t-replay", "executor", "gemini-2.5-pro", 120,
          ))
          self.assertEqual(sm.connection.execute("SELECT COUNT(*) FROM token_turns").fetchone()[0], 1)
          capped = evaluate_task_budget(
            sm.connection, "alpha-service", "t-replay",
            spec=BudgetSpec(enabled=True, max_total_tokens=119),
          )
          self.assertEqual(capped.total_tokens, 120)
          self.assertFalse(capped.within_budget)
          allowed = evaluate_task_budget(
            sm.connection, "alpha-service", "t-replay",
            spec=BudgetSpec(enabled=True, max_total_tokens=120),
          )
          self.assertEqual(allowed.total_tokens, 120)
          self.assertTrue(allowed.within_budget)
      with self.subTest(finding=5, case="custom registry collision checks"):
        custom = {"family": "custom", "executable": "local-runner", "default_model": "local-v1"}
        invalid = [
          {name: dict(custom)} for name in ("gemini", "antigravity", "claude-code")
        ] + [
          {"local-runner": {**custom, "aliases": ["gemini"]}},
          {"local-runner": dict(custom), "other-runner": {**custom, "aliases": ["local-runner"]}},
          {"local-runner": {**custom, "aliases": ["other-runner"]}, "other-runner": dict(custom)},
          {"local-runner": {**custom, "aliases": ["shared"]}, "other-runner": {**custom, "aliases": ["shared"]}},
        ]
        for config in invalid:
          for parse in (parse_custom_harnesses, build_registry):
            with self.subTest(config=config, parser=parse.__name__), self.assertRaises(ValueError):
              parse(config)
        valid = {"local-runner": {**custom, "aliases": ["lrun"]}}
        self.assertEqual(parse_custom_harnesses(valid)["local-runner"].aliases, ("lrun",))
        registry = build_registry(valid)
        self.assertEqual(registry["local-runner"].default_model, "local-v1")
        for builtin in ("claude", "codex", "agy"):
          self.assertIn(builtin, registry)
        self.assertEqual(get_adapter("lrun", custom_harnesses=valid).kind, "local-runner")
      with self.subTest(finding=6, case="live MCP initialize validation"):
        home = root / "live-mcp-home"
        agents = seed_home(home)
        valid_response = {"jsonrpc": "2.0", "id": 1, "result": {
          "protocolVersion": "2025-03-26", "capabilities": {},
        }}
        def check_server(spec: dict, expected: bool) -> None:
          (agents / "mcp.json").write_text(json.dumps({"mcpServers": {"probe": spec}}), encoding="utf-8")
          sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("claude",))
          report = doctor(home, agents, live_mcp=True)
          self.assertTrue(report["harnesses"]["claude"]["mcp_parity_ok"], report["checks"])
          self.assertTrue(report["harnesses"]["claude"]["guardrail_probe_ok"], report["checks"])
          self.assertIs(report["harnesses"]["claude"]["mcp_live_ok"], expected, report["checks"])
          live_check = next(check for check in report["checks"] if check["check"] == "live_mcp")
          self.assertIs(live_check["passed"], expected)
          self.assertIs(report["healthy"], expected, report["checks"])
        for output, expected in (("no result available", False), (json.dumps(valid_response), True)):
          with self.subTest(transport="stdio", output=output):
            check_server({"type": "stdio", "command": sys.executable, "args": [
              "-c", "import json, sys; request = json.loads(sys.stdin.readline()); "
              "assert request['method'] == 'initialize'; " + f"print({output!r})",
            ]}, expected)
        response = {"body": "", "content_type": "application/json"}
        requests: list[dict] = []
        class Handler(BaseHTTPRequestHandler):
          def do_POST(self) -> None:
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = response["body"].encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", response["content_type"])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
          def log_message(self, format: str, *args: object) -> None:
            pass
        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
          cases = (
            ("<html>login</html>", "text/html", False),
            (json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -1}}), "application/json", False),
            (json.dumps(valid_response), "application/json", True),
            (f"event: message\ndata: {json.dumps(valid_response)}\n\n", "text/event-stream", True),
          )
          for body, content_type, expected in cases:
            with self.subTest(transport="http", body=body):
              response.update(body=body, content_type=content_type)
              check_server({"type": "http", "url": f"http://127.0.0.1:{server.server_port}/mcp"}, expected)
          self.assertEqual(len(requests), len(cases))
          for request in requests:
            self.assertEqual((request["jsonrpc"], request["id"], request["method"]), ("2.0", 1, "initialize"))
            self.assertEqual(request["params"]["protocolVersion"], "2025-03-26")
        finally:
          server.shutdown()
          server.server_close()
          thread.join(timeout=5)
        self.assertFalse(thread.is_alive())
      with self.subTest(finding=7, case="custom critic dry-run default model"):
        cfg_path = root / "critic-config.json"
        cfg = OcxConfig(harnesses={"local-critic": {
          "family": "custom", "executable": "local-critic", "default_model": "local-critic-v1",
          "critic_argv_template": ["--review", "{model}"],
        }})
        save_config(cfg, cfg_path)
        repo = root / "critic-repo"
        repo.mkdir()
        db, state = root / "critic.db", root / "critic-state.json"
        with TaskStateMachine(db, state) as sm:
          sm.create_task(build_contract(
            task_id="t-critic", project="alpha-service", repo_root=str(repo), worktree=str(repo),
            goal="Preview custom critic", executor="claude", tier=2,
          ))
        with patch("ocx.cli.resolve_task_diff_range", return_value=("base", "head")), patch(
          "ocx.cli.get_changed_files", return_value=["parser.py"],
        ), patch("ocx.cli.get_review_diff", return_value="+fixed\n"), patch("ocx.cli.run_critic_review") as critic:
          args = [
            "--db", str(db), "--state-out", str(state), "review", "t-critic",
            "--reviewer", "local-critic", "--dry-run", "--json", "--config-path", str(cfg_path),
          ]
          code, output, err = self._run_cli(args)
          self.assertEqual(code, 0, err)
          preview = json.loads(output)
          self.assertEqual((preview["reviewer"], preview["model"]), ("local-critic", "local-critic-v1"))
          code, output, err = self._run_cli([*args, "--model", "local-critic-v2"])
          self.assertEqual(code, 0, err)
          self.assertEqual(json.loads(output)["model"], "local-critic-v2")
          critic.assert_not_called()
  def test_r4_round5_all_10_astra_edge_cases(self) -> None:
    import codecs
    import hashlib
    import shlex
    import sys
    from urllib.error import HTTPError
    from unittest.mock import MagicMock
    from ocx.backends import HerdrBackend
    from ocx.budgets import evaluate_task_budget
    from ocx.containers import translate_container_argv
    from ocx.schema import BudgetSpec
    def doctor(*, live_mcp: bool = False) -> dict:
      return run_harness_doctor(
        home_dir=home, agents_dir=agents, harnesses=("claude",), live_mcp=live_mcp,
        which_fn=lambda name: "/usr/bin/true" if name == "pitloop" else None,
      )
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      with self.subTest(finding=1):
        dockerfile = Path(__file__).resolve().parent.parent / "Dockerfile.worker"
        line = next(s for s in dockerfile.read_text().splitlines()
              if s.startswith("RUN printf ") and "> /usr/local/bin/agy" in s)
        wrapper = root / "agy"
        wrapper.write_text(codecs.decode(shlex.split(line)[2], "unicode_escape"), encoding="utf-8")
        gemini = root / "gemini"
        gemini.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
        wrapper.chmod(0o755)
        gemini.chmod(0o755)
        for prompt in ("--mode=auto", "--model=wrong", "Fix bug"):
          contract = build_contract(task_id="t-flags", project="demo", repo_root=str(root), executor="agy", goal="Fix",
                                    model="gemini-4-hydrogen-high")
          plan = get_adapter("agy").build_launch_plan(contract, prompt_text=prompt, restricted=True)
          argv = translate_container_argv(plan)
          result = subprocess.run([str(wrapper), *argv[1:]], capture_output=True, text=True, timeout=10,
                      env={**os.environ, "HOME": str(root / ".ocx-runtime-home"), "PATH": f"{root}{os.pathsep}{os.environ['PATH']}"})
          self.assertEqual(result.returncode, 0, result.stderr)
          received = json.loads(result.stdout)
          expected_prompt = attach_sandbox_browser_note(prompt, restricted=True)
          self.assertEqual(received, ["--model", "gemini-4-hydrogen-high", "--approval-mode", "auto_edit", f"--prompt={expected_prompt}"])
          self.assertNotIn("yolo", received)
          self.assertNotIn("wrong", received)
        for harness in ("claude", "codex"):
          argv = build_unattended_harness_argv(harness, [harness, "--mode=auto"], workdir=str(root), restricted=True)
          self.assertEqual(argv[-2:], ["--", "--mode=auto"])
      home = root / "home"
      agents = home / ".agents"
      (agents / "hooks").mkdir(parents=True)
      (agents / "AGENTS.md").write_text("# Shared contract\n")
      (agents / "hooks/guardrail_dispatch.py").write_text(_realistic_guard_script())
      (agents / "hooks/ocx_hook_bridge.py").write_text("print('{}')\n")
      with self.subTest(finding=2):
        friction = home / ".claude/context/friction-rules.md"
        friction.parent.mkdir(parents=True)
        friction.write_text("# Local rules\n")
        instruction_paths = (home / ".claude/CLAUDE.md", home / ".gemini/config/GEMINI.md")
        original = f"Never deploy on Friday\n@{friction}\n"
        for path in instruction_paths:
          path.parent.mkdir(parents=True, exist_ok=True)
          path.write_text(original)
          self.assertNotIn(str(agents / "AGENTS.md"), path.read_text())
        for _ in range(2):
          sync_harnesses(home_dir=home, agents_dir=agents)
          for path in instruction_paths:
            text = path.read_text()
            self.assertIn(original, text)
            self.assertEqual(text.count(str(friction)), 1)
            self.assertEqual(text.count(str(agents / "AGENTS.md")), 1)
      with self.subTest(finding=3), TaskStateMachine(root / "pricing.db") as sm:
        worktree = root / "workspace/projects/demo/.claude/worktrees/t-price"
        logs = root / "pricing-logs"
        logs.mkdir()
        sm.create_task(build_contract(task_id="t-price", project="demo", repo_root=str(worktree.parents[2]),
                       worktree=str(worktree), executor="agy", goal="Price usage"))
        (logs / "stream.jsonl").write_text(json.dumps({"session_id": "price", "cwd": str(worktree),
          "stats": {"models": {"gemini-4-hydrogen-high": {"tokens": {
            "prompt": 1000000, "input": 800000, "cached": 200000, "candidates": 100000, "total": 1100000,
          }}}}}) + "\n")
        result = sync_token_logs(sm.connection, claude_projects_dir=root / "none", codex_sessions_dirs=[],
                    gemini_dirs=[logs], max_age_days=None)
        self.assertEqual((result["turns_upserted"], result["parse_errors"]), (1, 0))
        row = sm.connection.execute("SELECT input_tokens, cache_read_tokens, output_tokens, total_tokens FROM token_turns").fetchone()
        self.assertEqual(tuple(row), (800000, 200000, 100000, 1100000))
        for cap, allowed in ((2.50, False), (2.64, True)):
          budget = evaluate_task_budget(sm.connection, "demo", "t-price", spec=BudgetSpec(enabled=True, max_cost_usd=cap))
          self.assertEqual(budget.estimated_cost_usd, 2.64)
          self.assertIs(budget.within_budget, allowed)
      for stream in (False, True):
        with self.subTest(finding=4, stream=stream), TaskStateMachine(root / f"replay-{stream}.db") as sm:
          logs = root / f"replay-{stream}"
          logs.mkdir()
          worktree = root / f"workspace/projects/demo/.claude/worktrees/t-replay-{stream}"
          payload = {"sessionId": "replay", "projectHash": hashlib.sha256(str(worktree).encode()).hexdigest()}
          turn = {"id": "turn", "model": "gemini-4-hydrogen-high", "tokens": {"input": 100, "output": 20, "total": 120}}
          path = logs / ("stream.jsonl" if stream else "session-replay.json")
          path.write_text(json.dumps({**payload, **turn} if stream else {**payload, "messages": [turn]}) + "\n")
          before = (path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
          kwargs = dict(claude_projects_dir=root / "none", codex_sessions_dirs=[], gemini_dirs=[logs], max_age_days=None)
          sync_token_logs(sm.connection, **kwargs)
          query = "SELECT project, task_id, role FROM token_turns"
          self.assertEqual(tuple(sm.connection.execute(query).fetchone()), (None, None, "planner"))
          tid = f"t-replay-{stream}"
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", tid).total_tokens, 0)
          sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(worktree.parents[2]),
                         worktree=str(worktree), executor="agy", goal="Refresh attribution"))
          sync_token_logs(sm.connection, **kwargs)
          self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino), before)
          self.assertEqual(tuple(sm.connection.execute(query).fetchone()), ("demo", tid, "executor"))
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", tid).total_tokens, 120)
          self.assertEqual(sm.connection.execute("SELECT COUNT(*) FROM token_turns").fetchone()[0], 1)
      with self.subTest(finding=5), TaskStateMachine(root / "ancestry.db") as sm:
        repo = root / "ancestry"
        repo.mkdir()
        def git(*args: str) -> str:
          return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            check=True, capture_output=True, text=True).stdout.strip()
        self.assertFalse((repo / ".git").exists())
        git("init", "-b", "main")
        git("commit", "--allow-empty", "-m", "Base")
        base = git("rev-parse", "HEAD")
        git("checkout", "-b", "ocx/t-revert")
        git("commit", "--allow-empty", "-m", "Candidate A")
        sha_a = git("rev-parse", "HEAD")
        git("commit", "--allow-empty", "-m", "Candidate B")
        sha_b = git("rev-parse", "HEAD")
        git("checkout", "main")
        git("merge", "--ff-only", sha_a)
        self.assertEqual(git("rev-parse", "HEAD"), sha_a)
        self.assertNotEqual(sha_a, sha_b)
        ancestry = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", sha_b, "main"], capture_output=True)
        self.assertEqual(ancestry.returncode, 1)
        (repo / ".git/refs/heads/ocx/t-revert").unlink()
        sm.create_task(build_contract(task_id="t-revert", project="demo", repo_root=str(repo), goal="Calibrate",
                       branch="ocx/t-revert", base_sha=base))
        for state in ("running", "ready_to_merge", "archived"):
          sm.transition_task("demo", "t-revert", state, source="archive_done" if state == "archived" else "test")
        for n, sha, verdict in ((1, sha_a, "approve"), (2, sha_b, "changes_requested")):
          save_critic_review(sm.connection, CriticReport("demo", "t-revert", n, "codex", "gpt-6-astra", base, sha,
            verdict, (), (), "Candidate review", 0.1, f"2026-12-03T10:0{n}:00Z"))
        sm.connection.commit()
        counts = calibrate_critic(sm.connection, project="demo")["overall"]
        self.assertEqual(tuple(counts[k] for k in ("tp_approved_merged", "tn_blocked_failed", "fp_approved_failed", "fn_blocked_merged")), (1, 1, 0, 0))
        self.assertEqual(counts["cohens_kappa"], 1.0)
      with self.subTest(finding=6):
        custom = {"local": {"family": "custom", "executable": "local", "default_model": "local-v1",
                  "argv_template": ["--prompt", "{prompt}", "--system", "rule1\nrule2"]}}
        contract = build_contract(task_id="t-herdr", project="demo", repo_root=str(root), goal="Fix",
                     executor="local", custom_harnesses=custom)
        for prompt in ("Fix bug", "Fix\nbug"):
          calls = []
          def run_herdr(cmd, plan):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"result": {"root_pane": "w1:p9"}}), stderr="")
          backend = HerdrBackend(runner=subprocess.run, env={"HERDR_ENV": "1"})
          plan = get_adapter("local", custom_harnesses=custom).build_launch_plan(contract, prompt_text=prompt)
          with patch.object(backend, "_run", side_effect=run_herdr):
            backend.launch(plan, task_id="t-herdr")
          start = next(c for c in calls if c[1:3] == ["agent", "start"])
          expected = ("--system", "rule1\nrule2") if "\n" in prompt else ("--prompt", prompt, "--system", "rule1\nrule2")
          self.assertEqual(tuple(start[start.index("--") + 1:]), expected)
          self.assertEqual([c[-1] for c in calls if c[1:3] == ["agent", "prompt"]], [prompt] if "\n" in prompt else [])
      with self.subTest(finding=7):
        settings_path = home / ".claude/settings.json"
        original_settings = settings_path.read_text()
        settings = json.loads(original_settings)
        write_guard = next(e for e in settings["hooks"]["PreToolUse"] if e["matcher"] == "Write|Edit|MultiEdit")
        for exit_code, healthy in ((2, True), (1, False)):
          code = "import sys; bad = 'doctor-probe-pkg' in sys.stdin.read(); " + f"sys.stderr.write('blocked' if bad else ''); sys.exit({exit_code} if bad else 0)"
          write_guard["hooks"][0]["command"] = f"{shlex.quote(sys.executable)} -c {shlex.quote(code)}"
          settings_path.write_text(json.dumps(settings))
          report = doctor()
          self.assertIs(report["harnesses"]["claude"]["guardrail_probe_ok"], healthy, report["checks"])
          self.assertIs(report["healthy"], healthy, report["checks"])
        settings_path.write_text(original_settings)
      with self.subTest(finding=8):
        sync_harnesses(home_dir=home, agents_dir=agents)
        url = "https://example.invalid/mcp"
        (agents / "mcp.json").write_text(json.dumps({"mcpServers": {"probe": {"type": "http", "url": url}}}))
        sync_harnesses(home_dir=home, agents_dir=agents)
        self.assertTrue(doctor()["healthy"])
        challenge = HTTPError(url, 401, "Unauthorized", {"WWW-Authenticate": 'Basic realm="admin"'}, None)
        with challenge, patch("urllib.request.urlopen", side_effect=challenge) as request:
          report = doctor(live_mcp=True)
          request.assert_called_once()
        self.assertFalse(report["harnesses"]["claude"]["mcp_live_ok"])
        self.assertFalse(report["healthy"])
        response = MagicMock(status=200)
        response.read.return_value = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
          "protocolVersion": "2025-03-26", "capabilities": {},
        }}).encode()
        with patch("urllib.request.urlopen") as request:
          request.return_value.__enter__.return_value = response
          report = doctor(live_mcp=True)
        self.assertTrue(report["harnesses"]["claude"]["mcp_live_ok"])
        self.assertTrue(report["healthy"], report["checks"])
      with self.subTest(finding=9), TaskStateMachine(root / "aliases.db", root / "aliases.json") as sm:
        cfg = OcxConfig(harnesses={"local-critic": {"family": "custom", "executable": "local-critic", "default_model": "local-v1",
          "aliases": ["local-alias"], "critic_argv_template": ["--review", "{prompt}"]}})
        cfg_path = root / "config.json"
        save_config(cfg, cfg_path)
        task = sm.create_task(build_contract(task_id="t-alias", project="demo", repo_root=str(root), goal="Review", tier=2))
        for alias, canonical in (("gemini", "gemini"), ("local-alias", "local-critic")):
          with patch("ocx.cli.resolve_task_diff_range", return_value=("base", "head")), patch(
            "ocx.cli.get_changed_files", return_value=["parser.py"]), patch("ocx.cli.get_review_diff", return_value="+fixed\n"):
            rc, output, err = self._run_cli(["--db", str(root / "aliases.db"), "--state-out", str(root / "aliases.json"),
              "review", "t-alias", "--reviewer", alias, "--dry-run", "--json", "--config-path", str(cfg_path)])
          self.assertEqual(rc, 0, err)
          runner = lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"verdict": "approve", "summary": "Clean", "blockers": [], "notes": []}), stderr="")
          actual = run_critic_review(task, base_sha="base", head_sha="head", diff_text="+fixed\n", round_num=1,
                       reviewer=alias, custom_harnesses=cfg.harnesses, runner=runner)
          self.assertEqual((json.loads(output)["reviewer"], actual.reviewer, actual.verdict), (canonical, canonical, "approve"))
      with self.subTest(finding=10):
        (agents / "mcp.json").unlink()
        skill = agents / "skills/sample-skill/SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("# Sample skill\n")
        self.assertFalse((home / ".claude/skills").exists())
        sync_harnesses(home_dir=home, agents_dir=agents)
        self.assertTrue((home / ".claude/skills/sample-skill/SKILL.md").is_file())
        report = doctor()
        self.assertTrue(report["harnesses"]["claude"]["skills_ok"])
        self.assertTrue(report["healthy"], report["checks"])
        (home / ".claude/skills/sample-skill").unlink()
        report = doctor()
        self.assertFalse(report["harnesses"]["claude"]["skills_ok"])
        self.assertFalse(report["healthy"])
  def test_r4_round6_all_6_astra_edge_cases(self) -> None:
    from ocx.backends import ExecutorPoolBackend, HerdrBackend
    from ocx.budgets import evaluate_task_budget
    from ocx.containers import CONTAINER_RUNTIME_HOME_REL
    from ocx.schema import BackendHandle, BudgetSpec
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      custom = {"pool-custom": {"family": "custom", "executable": "local-cli", "default_model": "local-v1",
        "argv_template": ["{prompt}"], "restricted_argv_template": ["--read-only", "{prompt}"]}}
      with self.subTest(finding=1):
        contract = build_contract(task_id="t-safe", project="demo", repo_root=str(root), goal="Inspect",
                     executor="pool-custom", custom_harnesses=custom)
        plan = get_adapter("pool-custom", custom_harnesses=custom).build_launch_plan(
          contract, prompt_text="line1\nline2", restricted=True)
        self.assertEqual(plan.herdr_args, ("--read-only", "line1\nline2"))
        calls = []
        def run_herdr(cmd, plan):
          calls.append(cmd)
          return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"result": {"root_pane": "w1:p1"}}), stderr="")
        backend = HerdrBackend(runner=subprocess.run, env={"HERDR_ENV": "1"})
        with patch.object(backend, "_run", side_effect=run_herdr):
          backend.launch(plan, task_id="t-safe")
        starts = [c for c in calls if c[1:3] == ["agent", "start"]]
        self.assertEqual(len(starts), 1)
        self.assertEqual(tuple(starts[0][starts[0].index("--") + 1:]), ("--read-only",))
        self.assertEqual([c[-1] for c in calls if c[1:3] == ["agent", "prompt"]], ["line1\nline2"])
      for container in (False, True):
        with self.subTest(finding=2, container=container):
          db = root / f"usage-{container}.db"
          mount = root / "mount"
          worktree = root / "workspace/projects/demo/.claude/worktrees/t-usage"
          logs = mount / CONTAINER_RUNTIME_HOME_REL / ".gemini" if container else root / "logs"
          payload = {"sessionId": "snapshot", "cwd": str(worktree), "messages": [{"id": "turn",
            "model": "gemini-2.5-pro", "tokens": {"input": 100, "output": 20, "total": 120}}]}
          with TaskStateMachine(db, root / f"usage-{container}.json") as sm:
            sm.create_task(build_contract(task_id="t-usage", project="demo", repo_root=str(worktree.parents[2]),
                           worktree=str(worktree), executor="agy", goal="Count usage"))
            for cached, expected in ((None, (100, 0, 20, 120)), (80, (20, 80, 20, 120))):
              if cached is not None:
                payload["messages"][0]["tokens"]["cached"] = cached
              logs.mkdir(parents=True, exist_ok=True)
              (logs / "session-snapshot.json").write_text(json.dumps(payload), encoding="utf-8")
              if container:
                count = ingest_container_runtime_usage(mount, project="demo", task_id="t-usage",
                                   host_worktree=str(worktree), db_path=db)
                self.assertEqual(count, 1)
              else:
                result = sync_token_logs(sm.connection, claude_projects_dir=root / "none",
                  codex_sessions_dirs=[], gemini_dirs=[logs], max_age_days=None)
                self.assertEqual((result["turns_upserted"], result["parse_errors"]), (1, 0))
              rows = sm.connection.execute(
                "SELECT input_tokens, cache_read_tokens, output_tokens, total_tokens FROM token_turns").fetchall()
              self.assertEqual([tuple(row) for row in rows], [expected])
            for cap, allowed in ((119, False), (150, True)):
              budget = evaluate_task_budget(sm.connection, "demo", "t-usage",
                            spec=BudgetSpec(enabled=True, max_total_tokens=cap))
              self.assertEqual(budget.total_tokens, 120)
              self.assertIs(budget.within_budget, allowed)
      home = root / "home"
      agents = home / ".agents"
      agents.mkdir(parents=True)
      (agents / "AGENTS.md").write_text("# Shared contract\n", encoding="utf-8")
      with self.subTest(finding=3):
        servers = {"api": {"type": "http", "url": "https://example.invalid/mcp", "bearer_token_env_var": "TOK_NEW"}}
        (agents / "mcp.json").write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
        self.assertFalse((home / ".claude.json").exists())
        sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("claude",), mcp_servers=servers)
        path = home / ".claude.json"
        original = path.read_text(encoding="utf-8")
        entry = json.loads(original)["mcpServers"]["api"]
        self.assertEqual(entry["headers"], {"Authorization": "Bearer ${TOK_NEW}"})
        self.assertNotIn("bearer_token_env_var", entry)
        for text, parity in ((original, True), (original.replace("${TOK_NEW}", "${TOK_OLD}"), False)):
          path.write_text(text, encoding="utf-8")
          report = run_harness_doctor(home_dir=home, agents_dir=agents, harnesses=("claude",), which_fn=lambda _: None)
          self.assertIs(report["harnesses"]["claude"]["mcp_parity_ok"], parity)
      with self.subTest(finding=4):
        cfg_path = root / "pool-config.json"
        save_config(OcxConfig(default_executor="pool-custom", harnesses=custom), cfg_path)
        db, state = root / "pool.db", root / "pool-state.json"
        with TaskStateMachine(db, state) as sm:
          sm.create_task(build_contract(task_id="t-pool", project="demo", repo_root=str(root), goal="Pool",
            worktree=str(root / "pool-wt"), executor="pool-custom", custom_harnesses=custom), custom_harnesses=custom)
        children = []
        def launch_pool(backend, plan, *, task_id, wait=False):
          self.assertEqual((plan.executor, task_id, wait), ("pool-custom", "t-pool", False))
          children.append(backend._ocx_argv_builder("w1:p1"))
          return BackendHandle(backend="pool", pane_id="w1:p1")
        with patch.dict(os.environ, {"OCX_CONFIG_PATH": str(cfg_path)}), patch.object(
          ExecutorPoolBackend, "launch", autospec=True, side_effect=launch_pool) as launch:
          rc, _, err = self._run_cli(["--db", str(db), "--state-out", str(state), "run", "t-pool", "--pool"])
        self.assertEqual(rc, 0, err)
        launch.assert_called_once()
        self.assertEqual(children[0].count("--config-path"), 1)
        index = children[0].index("--config-path")
        self.assertEqual(children[0][index:index + 2], ["--config-path", str(cfg_path)])
      with self.subTest(finding=5), TaskStateMachine(root / "kappa.db", root / "kappa.json") as sm:
        keys = ("tp_approved_merged", "tn_blocked_failed", "fp_approved_failed", "fn_blocked_merged")
        for n in range(4):
          tid = f"t-kappa-{n}"
          sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(root / "absent"), goal="Calibrate"))
          states = ("running", "ready_to_merge", "archived") if n < 3 else ("running", "failed")
          for state_name in states:
            sm.transition_task("demo", tid, state_name, source="merge" if state_name == "archived" else "test")
          save_critic_review(sm.connection, CriticReport("demo", tid, 1, "codex", "gpt-6-astra", "base", f"head-{n}",
            "approve" if n < 3 else "changes_requested", (), (), "Review", 0.1, "2026-12-03T10:00:00Z"))
          sm.connection.commit()
          if n >= 2:
            counts = calibrate_critic(sm.connection, project="demo")["overall"]
            self.assertEqual(tuple(counts[k] for k in keys), (3, n - 2, 0, 0))
            if n == 2:
              self.assertIsNone(counts["cohens_kappa"])
            else:
              self.assertEqual(counts["cohens_kappa"], 1.0)
      with self.subTest(finding=6):
        home = root / "invalid-home"
        agents = home / ".agents"
        agents.mkdir(parents=True)
        (agents / "AGENTS.md").write_text("# Shared contract\n", encoding="utf-8")
        settings = home / ".claude/settings.json"
        settings.parent.mkdir()
        settings.write_text('{"hooks": []}', encoding="utf-8")
        before = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
        self.assertFalse((home / ".claude/CLAUDE.md").exists())
        with self.assertRaisesRegex(ValueError, "hooks object"):
          sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("claude",))
        self.assertFalse((home / ".claude/CLAUDE.md").exists())
        self.assertEqual({p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}, before)
        settings.write_text('{"hooks": {}}', encoding="utf-8")
        sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("claude",))
        self.assertTrue((home / ".claude/CLAUDE.md").is_file())
  def test_r4_round7_all_5_astra_edge_cases(self) -> None:
    from ocx.budgets import evaluate_task_budget
    from ocx.critic import list_critic_reviews
    from ocx.schema import VerificationReport
    from ocx.verifier import get_latest_verification, save_verification
    def seed_agents(agents: Path) -> None:
      (agents / "hooks").mkdir(parents=True)
      (agents / "AGENTS.md").write_text("# Shared contract\n", encoding="utf-8")
      (agents / "hooks/guardrail_dispatch.py").write_text(_realistic_guard_script(), encoding="utf-8")
      (agents / "hooks/ocx_hook_bridge.py").write_text("print('{}')\n", encoding="utf-8")
    which = lambda name: "/usr/bin/true" if name == "pitloop" else None
    keys = ("tp_approved_merged", "tn_blocked_failed", "fp_approved_failed", "fn_blocked_merged")
    with tempfile.TemporaryDirectory() as tmp:
      root = Path(tmp)
      for transcript_first in (True, False):
        with self.subTest(finding=1, transcript_first=transcript_first), TaskStateMachine(root / f"usage-{transcript_first}.db") as sm:
          worktree = root / f"workspace/projects/demo/.claude/worktrees/t-{transcript_first}"
          tid = f"t-{transcript_first}"
          sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(worktree.parents[2]),
                         worktree=str(worktree), executor="agy", goal="Count once"))
          logs = root / f"logs-{transcript_first}"
          logs.mkdir()
          tokens = {"input": 100, "output": 20, "total": 120}
          transcript = json.dumps({"sessionId": "s1", "cwd": str(worktree), "messages": [
            {"id": "turn", "model": "gemini-2.5-pro", "tokens": tokens}]})
          stream = "\n".join(json.dumps(row) for row in (
            {"type": "init", "session_id": "s1", "cwd": str(worktree)},
            {"type": "result", "stats": {"models": {"gemini-2.5-pro": {"tokens": tokens}}}})) + "\n"
          files = [("session-s1.json", transcript), ("stream.jsonl", stream)]
          for name, content in files if transcript_first else reversed(files):
            (logs / name).write_text(content, encoding="utf-8")
            result = sync_token_logs(sm.connection, claude_projects_dir=root / "none", codex_sessions_dirs=[],
                        gemini_dirs=[logs], max_age_days=None)
            self.assertEqual(result["parse_errors"], 0)
            self.assertEqual(evaluate_task_budget(sm.connection, "demo", tid).total_tokens, 120)
      with self.subTest(finding=2), TaskStateMachine(root / "overrides.db") as sm:
        repo = root / "repo"
        repo.mkdir()
        def git(*args: str) -> str:
          return subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
            "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            check=True, capture_output=True, text=True).stdout.strip()
        self.assertFalse((repo / ".git").exists())
        git("init", "-b", "main")
        git("commit", "--allow-empty", "-m", "Base")
        base = git("rev-parse", "HEAD")
        for tid, state in (("t-ny", "needs_you"), ("t-fl", "failed")):
          git("checkout", "-b", f"ocx/{tid}", "main")
          git("commit", "--allow-empty", "-m", tid)
          head = git("rev-parse", "HEAD")
          sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(repo), goal="Calibrate",
                         branch=f"ocx/{tid}", base_sha=base))
          save_critic_review(sm.connection, CriticReport("demo", tid, 1, "codex", "gpt-6-astra", base, head,
            "changes_requested", (), (), "Blocked", 0.1, "2026-12-03T10:00:00Z"))
          sm.connection.commit()
          sm.transition_task("demo", tid, "running", source="test")
          sm.transition_task("demo", tid, state, source="test")
        self.assertEqual(tuple(calibrate_critic(sm.connection)["overall"][k] for k in keys), (0, 1, 0, 0))
        git("checkout", "main")
        for tid in ("t-ny", "t-fl"):
          git("merge", "--no-ff", "-m", f"Merge {tid}", f"ocx/{tid}")
          sm.transition_task("demo", tid, "archived", source="archive_done")
        self.assertEqual(tuple(calibrate_critic(sm.connection)["overall"][k] for k in keys), (0, 0, 0, 2))
      with self.subTest(finding=3), TaskStateMachine(root / "reuse.db") as sm:
        contract = build_contract(task_id="t-reuse", project="demo", repo_root=str(root / "absent"), goal="Reuse")
        sm.create_task(contract)
        save_critic_review(sm.connection, CriticReport("demo", "t-reuse", 1, "codex", "gpt-6-astra", "base", "old-head",
          "approve", (), (), "Approved", 0.1, "2026-12-03T10:00:00Z"))
        save_verification(sm.connection, VerificationReport("demo", "t-reuse", "base", "old-head", True,
          (), (), (), (), 0.1, "2026-12-03T10:01:00Z"))
        sm.transition_task("demo", "t-reuse", "archived", source="queue")
        self.assertEqual(calibrate_critic(sm.connection)["overall"]["tp_approved_merged"], 1)
        sm.create_task(contract)
        for state in ("running", "failed"):
          sm.transition_task("demo", "t-reuse", state, source="test")
        counts = calibrate_critic(sm.connection)["overall"]
        self.assertEqual((counts["fp_approved_failed"], counts["n_tasks"]), (0, 0))
        self.assertEqual(list_critic_reviews(sm.connection, "demo", "t-reuse"), [])
        self.assertIsNone(get_latest_verification(sm.connection, "demo", "t-reuse"))
      with self.subTest(finding=4):
        home, agents = root / "home", root / "agents"
        seed_agents(agents)
        sync_harnesses(home_dir=home, agents_dir=agents)
        canonical, stale, wrong = agents / "skills/demo", home / ".claude/skills/demo", root / "unrelated"
        for path in (canonical, stale, wrong):
          path.mkdir(parents=True, exist_ok=True)
        (canonical / "SKILL.md").write_text("v2", encoding="utf-8")
        (stale / "SKILL.md").write_text("v1", encoding="utf-8")
        codex = home / ".codex/skills/demo"
        codex.parent.mkdir(parents=True, exist_ok=True)
        codex.symlink_to(wrong)
        report = run_harness_doctor(home_dir=home, agents_dir=agents, which_fn=which)
        self.assertFalse(report["healthy"])
        for harness in ("claude", "codex"):
          self.assertFalse(report["harnesses"][harness]["skills_ok"])
        synced = sync_harnesses(home_dir=home, agents_dir=agents)
        self.assertEqual((Path(synced["backup_dir"]) / "claude__skills__demo/SKILL.md").read_text(), "v1")
        for path in (stale, codex):
          self.assertTrue(path.is_symlink())
          self.assertEqual(path.resolve(), canonical.resolve())
        self.assertTrue(run_harness_doctor(home_dir=home, agents_dir=agents, which_fn=which)["healthy"])
      with self.subTest(finding=5):
        seed_agents(root / "rel-agents")
        original_cwd = Path.cwd()
        try:
          os.chdir(root)
          sync_harnesses(home_dir=Path("rel-home"), agents_dir=Path("rel-agents"))
          link = root / "rel-home/.codex/AGENTS.md"
          self.assertEqual(link.resolve(), (root / "rel-agents/AGENTS.md").resolve())
          self.assertTrue(os.readlink(link).startswith("/"))
          self.assertTrue(run_harness_doctor(home_dir=Path("rel-home"), agents_dir=Path("rel-agents"), which_fn=which)["healthy"])
        finally:
          os.chdir(original_cwd)
  def test_r4_round8_all_7_astra_edge_cases(self) -> None:
    import codecs,shlex,sys,tomllib
    from ocx.containers import CONTAINER_RUNTIME_HOME_REL
    from ocx.critic import list_critic_reviews
    from ocx.schema import SQLITE_DDL,VerificationReport
    from ocx.verifier import get_latest_verification,save_verification
    eq = self.assertEqual
    tmp = self.enterContext(tempfile.TemporaryDirectory())
    r = Path(tmp)
    c = build_contract(task_id="t",project="demo",repo_root=tmp,executor="agy",goal="Fix")
    plan = get_adapter("agy").build_launch_plan(c,prompt_text="Fix")
    for key in ("GOOGLE_API_KEY","GEMINI_API_KEY"):
      path = ContainerBackend(auth_env={key: "k"})._prepare_harness_runtime_env_file(plan)
      self.addCleanup(path.unlink)
      eq("GOOGLE_GENAI_USE_VERTEXAI=true" in path.read_text(),key == "GOOGLE_API_KEY")
    line = next(s for s in (Path(__file__).parents[1] / "Dockerfile.worker").read_text().splitlines() if "> /usr/local/bin/agy" in s)
    with patch.dict(os.environ,{"HOME": str(r / ".ocx-runtime-home"),"GOOGLE_API_KEY": "k"},clear=True),patch.object(sys,"argv",["agy","--mode","accept-edits","-p","Fix"]),patch("os.execvp"):
      exec(codecs.decode(shlex.split(line)[2],"unicode_escape"),{})
      eq(os.environ["GOOGLE_GENAI_USE_VERTEXAI"],"true")
    rules = tomllib.loads((r / ".ocx-runtime-home/.gemini/policies/ocx-restricted.toml").read_text())["rule"]
    self.assertTrue(any(r["toolName"] == "run_shell_command" and r["decision"] == "allow" for r in rules))
    for boxed,total in ((False,1200),(True,120)):
      mount = r / f"mount-{boxed}"
      logs = mount / CONTAINER_RUNTIME_HOME_REL / ".gemini" if boxed else mount
      stream = json.dumps({"type": "result","session_id": "s1","stats": {"input_tokens": total}}) + "\n"
      session = json.dumps({"sessionId": "s1","messages": [{"id": "m1","tokens": {"input": 120}}]})
      db = r / f"u-{boxed}.db"
      with TaskStateMachine(db) as m:
        for name,content in (("stream.jsonl",stream),("session-1.json",session)):
          logs.mkdir(parents=True,exist_ok=True)
          (logs / name).write_text(content)
          if boxed:
            ingest_container_runtime_usage(mount,project="demo",task_id="t",host_worktree=tmp,db_path=db)
          else:
            sync_token_logs(m.connection,claude_projects_dir=r / "none",codex_sessions_dirs=[],gemini_dirs=[logs],max_age_days=None)
          eq(m.connection.execute("SELECT SUM(total_tokens) FROM token_turns").fetchone()[0],total)
    db = r / "old.db"
    with contextlib.closing(sqlite3.connect(db)) as conn:
      conn.executescript(SQLITE_DDL.replace("    superseded INTEGER NOT NULL DEFAULT 0,\n",""))
      conn.execute("INSERT INTO tasks (project,task_id,repo_root,branch,base_ref,goal,state,created_at,updated_at) "
        "VALUES ('demo','t','/absent','ocx/t','main','g','failed','2026-12-03','2026-12-03')")
      conn.executemany("INSERT INTO task_events (project,task_id,to_state,source,created_at) VALUES " "('demo','t','queued','cut',?)",[("2026-12-01",),("2026-12-03",)])
      save_critic_review(conn,CriticReport("demo","t",1,"codex","m","b","a","approve",(),(),"ok",0.1,"2026-12-02"))
      save_verification(conn,VerificationReport("demo","t","b","a",True,(),(),(),(),0.1,"2026-12-02"))
    with TaskStateMachine(db) as m:
      eq([m.connection.execute(f"SELECT superseded FROM {t}").fetchone()[0] for t in ("critic_reviews","verifications")],[1,1])
      eq(calibrate_critic(m.connection)["overall"]["n_tasks"],0)
      eq(list_critic_reviews(m.connection,"demo","t"),[])
      self.assertIsNone(get_latest_verification(m.connection,"demo","t"))
    repo = r / "repo"; repo.mkdir()
    def git(*args: str) -> str:
      return subprocess.check_output(["git","-C",str(repo),"-c","user.name=T","-c","user.email=t@x.invalid","-c","commit.gpgsign=false","-c","core.hooksPath=/dev/null",*args],stderr=subprocess.PIPE,text=True).strip()
    git("init","-b","main"); git("commit","--allow-empty","-m","b")
    base = git("rev-parse","HEAD")
    git("checkout","-b","ocx/t-hfix")
    for content in ("A","B"):
      (repo / "fix").write_text(content)
      git("add","fix"); git("commit","-m",content)
      if content == "A": head = git("rev-parse","HEAD")
    git("checkout","main"); git("merge","--no-ff","ocx/t-hfix","-m","B")
    git("branch","-d","ocx/t-hfix")
    db = r / "cli.db"
    with TaskStateMachine(db) as m:
      m.create_task(build_contract(task_id="t-hfix",project="demo",repo_root=str(repo),goal="Fix",branch="ocx/t-hfix",base_sha=base))
      save_critic_review(m.connection,CriticReport("demo","t-hfix",1,"codex","m",base,head,"changes_requested",(),(),"Fix",0.1,"2026-12-03"))
      m.connection.commit()
      m.transition_task("demo","t-hfix","archived",source="archive_done")
      counts = calibrate_critic(m.connection)["overall"]
      eq((counts["tn_blocked_failed"],counts["fn_blocked_merged"]),(1,0))
    cfg = r / "c.json"
    save_config(OcxConfig(default_executor="local-exec",harnesses={"local-exec": {"family": "custom","executable": "local-cli","default_model": "m","argv_template": ["{prompt}"]}}),cfg)
    args = ["--db",str(db),"--state-out",str(r / "s")]
    code,_,_ = self._run_cli(args + ["cut","t-bad","--repo",str(repo),"--goal","g","--executor","typo"])
    self.assertTrue(code)
    eq(git("branch","--list","ocx/t-bad"),"")
    self.assertFalse((repo / ".claude/worktrees/t-bad").exists())
    code,out,err = self._run_cli(args + ["run","t-hfix","--executor","auto","--dry-run","--json","--config-path",str(cfg)])
    eq((code,json.loads(out)["executor"]),(0,"local-exec"),err)
  def test_r4_round9_all_6_astra_edge_cases(self) -> None:
    import codecs, shlex, sys
    from ocx.backends import ExecutorPoolBackend
    from ocx.budgets import evaluate_task_budget
    from ocx.schema import BackendHandle
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    with self.subTest(finding=1):
      line = next(s for s in (Path(__file__).parents[1] / "Dockerfile.worker").read_text().splitlines()
            if "> /usr/local/bin/agy" in s)
      wrapper = codecs.decode(shlex.split(line)[2], "unicode_escape")
      exists = os.path.exists
      for name, writes in (("host-home", False), (".ocx-runtime-home", True)):
        home = r / name
        with patch.dict(os.environ, {"HOME": str(home)}, clear=True), patch.object(
          sys, "argv", ["agy", "--mode", "accept-edits", "-p", "Fix"]
        ), patch("os.path.exists", side_effect=lambda p: False if p == "/.dockerenv" else exists(p)), patch("os.execvp") as launch:
          exec(wrapper, {})
        launch.assert_called_once_with("gemini", ["gemini", "--approval-mode", "auto_edit", "--prompt=Fix"])
        self.assertIs((home / ".gemini/policies/ocx-restricted.toml").exists(), writes)
    with self.subTest(finding=2), TaskStateMachine(r / "prices.db") as sm:
      wt = r / "workspace/projects/demo/.claude/worktrees/t-price"
      sm.create_task(build_contract(task_id="t-price", project="demo", repo_root=str(wt.parents[2]),
                     worktree=str(wt), executor="agy", goal="Price partial usage"))
      logs = r / "logs"
      logs.mkdir()
      high, flash = "gemini-4-hydrogen-high", "gemini-2.5-flash"
      (logs / "stream.jsonl").write_text(json.dumps({"type": "result", "session_id": "s1", "cwd": str(wt),
        "stats": {"models": {model: {"tokens": {"input": 1_000_000}} for model in (high, flash)}}}) + "\n")
      kwargs = dict(claude_projects_dir=r / "none", codex_sessions_dirs=[], gemini_dirs=[logs], max_age_days=None)
      for transcript in (False, True):
        if transcript:
          (logs / "session-1.json").write_text(json.dumps({"sessionId": "s1", "cwd": str(wt), "messages": [
            {"id": "m1", "model": high, "tokens": {"input": 1_000_000}}]}))
        self.assertEqual(sync_token_logs(sm.connection, **kwargs)["parse_errors"], 0)
        budget = evaluate_task_budget(sm.connection, "demo", "t-price")
        self.assertEqual(budget.estimated_cost_usd, 3.25)
        self.assertEqual(budget.total_tokens, 2_000_000)
    with self.subTest(finding=3), TaskStateMachine(r / "merge.db") as sm:
      repo = r / "repo"
      repo.mkdir()
      def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
          "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
          *args], stderr=subprocess.PIPE, text=True).strip()
      self.assertFalse((repo / ".git").exists())
      git("init", "-b", "main")
      git("commit", "--allow-empty", "-m", "Base")
      base = git("rev-parse", "HEAD")
      git("checkout", "-b", "ocx/t-ok")
      git("commit", "--allow-empty", "-m", "A")
      head = git("rev-parse", "HEAD")
      sm.create_task(build_contract(task_id="t-ok", project="demo", repo_root=str(repo), goal="Calibrate",
                     branch="ocx/t-ok", base_sha=base))
      save_critic_review(sm.connection, CriticReport("demo", "t-ok", 1, "codex", "m", base, head,
        "approve", (), (), "Approved", 0.1, "2026-12-03"))
      sm.connection.commit()
      git("checkout", "main")
      git("merge", "--ff-only", "ocx/t-ok")
      git("branch", "-d", "ocx/t-ok")
      git("commit", "--allow-empty", "-m", "B")
      git("checkout", "-b", "unrelated")
      git("commit", "--allow-empty", "-m", "C")
      git("checkout", "main")
      git("merge", "--no-ff", "unrelated", "-m", "Merge C")
      sm.transition_task("demo", "t-ok", "archived", source="archive_done")
      counts = calibrate_critic(sm.connection)["overall"]
      self.assertEqual((counts["tp_approved_merged"], counts["fp_approved_failed"]), (1, 0))
    with self.subTest(finding=4), TaskStateMachine(r / "reuse.db") as sm:
      for harness, tokens in (("claude", 1_000_000), ("agy", 100)):
        sm.create_task(build_contract(task_id="t-tok", project="demo", repo_root=str(r), goal="Reuse", executor=harness))
        sm.connection.execute("INSERT INTO token_turns (turn_key,harness,session_id,ts,project,task_id,role,model,input_tokens,total_tokens) "
          "VALUES (?,?,?,?,'demo','t-tok','executor',?,?,?)",
          (harness, harness, harness, "2099-01-01T00:00:00Z", harness, tokens, tokens))
        sm.connection.commit()
        if harness == "claude":
          sm.transition_task("demo", "t-tok", "archived", source="test")
      for state in ("running", "ready_to_merge"):
        sm.transition_task("demo", "t-tok", state, source="test")
      seed_verified(sm.connection, "demo", "t-tok")
      score = evaluate_harness_suite(sm.connection, harnesses=["agy"])["scorecard"][0]
      self.assertEqual(score["mean_tokens"], 100.0)
      self.assertEqual(evaluate_task_budget(sm.connection, "demo", "t-tok").total_tokens, 100)
    with self.subTest(finding=5):
      cfg = r / "config.json"
      save_config(OcxConfig(), cfg)
      relative = os.path.relpath(cfg, Path.cwd())
      self.assertFalse(Path(relative).is_absolute())
      db, state = r / "pool.db", r / "pool.json"
      children = []
      def launch_pool(backend, plan, *, task_id, wait=False):
        children.append(backend._ocx_argv_builder("w1:p1"))
        return BackendHandle(backend="pool", pane_id="w1:p1")
      for via_env in (True, False):
        tid = f"t-pool-{via_env}"
        with TaskStateMachine(db, state) as sm:
          sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(r), goal="Pool", executor="claude"))
        with patch.dict(os.environ, {"OCX_CONFIG_PATH": relative if via_env else ""}), patch.object(
          ExecutorPoolBackend, "launch", autospec=True, side_effect=launch_pool) as launch:
          args = ["--db", str(db), "--state-out", str(state), "run", tid, "--pool"]
          code, _, err = self._run_cli(args + ([] if via_env else ["--config-path", relative]))
        self.assertEqual(code, 0, err)
        launch.assert_called_once()
        child = children[-1]
        self.assertEqual(child.count("--config-path"), 1)
        value = child[child.index("--config-path") + 1]
        self.assertTrue(value.startswith("/"))
        self.assertEqual(Path(value).resolve(), cfg.resolve())
    with self.subTest(finding=6):
      home, agents = r / "home", r / "agents"
      (agents / "hooks").mkdir(parents=True)
      (agents / "AGENTS.md").write_text("# Shared contract\n")
      (agents / "hooks/guardrail_dispatch.py").write_text(_realistic_guard_script())
      (agents / "hooks/ocx_hook_bridge.py").write_text("print('{}')\n")
      paths = [home / p for p in (".claude/settings.json", ".codex/hooks.json", ".gemini/config/hooks.json")]
      for path in paths:
        path.parent.mkdir(parents=True)
        hooks = {"PreToolUse": [{"matcher": "*", "hooks": [
          {"type": "command", "command": "python3 /missing/guardrail_dispatch.py"},
          {"type": "command", "command": "echo '{\"keep-me\":true}'"}]}]}
        path.write_text(json.dumps({"user-guards" if ".gemini" in path.parts else "hooks": hooks}))
      sync_harnesses(home_dir=home, agents_dir=agents)
      for path in paths:
        self.assertNotIn("/missing/guardrail_dispatch.py", path.read_text())
        self.assertIn("keep-me", path.read_text())
      report = run_harness_doctor(home_dir=home, agents_dir=agents,
        which_fn=lambda name: "/usr/bin/true" if name == "pitloop" else None)
      self.assertIs(report["healthy"], True, report["checks"])
  def test_r4_round10_all_6_astra_and_session_close_edge_cases(self) -> None:
    from ocx.backends import HerdrBackend
    from ocx.budgets import evaluate_task_budget
    from ocx.hooks import process_hook_stdin
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    eq = self.assertEqual
    for flag in ("--query", "--custom-opt"):
      with self.subTest(finding=1, flag=flag):
        custom = {"local": {"family": "custom", "executable": "local-cli", "default_model": "m",
          "argv_template": [flag, "{prompt}", "--model", "{model}"]}}
        contract = build_contract(task_id="t-prompt", project="demo", repo_root=str(r), goal="Prompt",
          executor="local", custom_harnesses=custom)
        plan = get_adapter("local", custom_harnesses=custom).build_launch_plan(contract, prompt_text="line1\nline2")
        calls = []
        def run_herdr(cmd, plan):
          calls.append(cmd)
          return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps({"result": {"root_pane": "w1:p1"}}), stderr="")
        backend = HerdrBackend(runner=subprocess.run, env={"HERDR_ENV": "1"})
        with patch.object(backend, "_run", side_effect=run_herdr):
          backend.launch(plan, task_id="t-prompt")
        starts = [c for c in calls if c[1:3] == ["agent", "start"]]
        eq(len(starts), 1)
        eq(tuple(starts[0][starts[0].index("--") + 1:]),
          ("--model", "m") if flag == "--query" else (flag, "line1\nline2", "--model", "m"))
        eq([c[-1] for c in calls if c[1:3] == ["agent", "prompt"]], ["line1\nline2"] if flag == "--query" else [])
    with self.subTest(finding=2):
      db = r / "malformed.db"
      with TaskStateMachine(db) as sm:
        contract = build_contract(task_id="t-reuse", project="demo", repo_root=str(r), goal="Reuse")
        sm.create_task(contract)
        sm.transition_task("demo", "t-reuse", "archived", source="test")
        sm.create_task(contract)
        eq(sum(e.source == "cut" for e in sm.get_events("demo", "t-reuse")), 2)
        sm.connection.execute("INSERT INTO token_turns (turn_key,harness,session_id,ts,project,task_id,role,model) "
          "VALUES ('bad','agy','bad','not-a-date','demo','t-reuse','executor','m')")
        sm.connection.commit()
      with TaskStateMachine(db) as sm:
        eq(sm.find_task("t-reuse").state, "queued")
        eq(sm.connection.execute("SELECT ts FROM token_turns WHERE turn_key='bad'").fetchone()[0], "not-a-date")
    for finding in (3, 4):
      with self.subTest(finding=finding), TaskStateMachine(r / f"stream-{finding}.db") as sm:
        wt = r / f"case-{finding}/workspace/projects/demo/.claude/worktrees/t-s"
        contract = build_contract(task_id="t-s", project="demo", repo_root=str(wt.parents[2]),
          worktree=str(wt), executor="agy", goal="Count once")
        sm.create_task(contract)
        logs = r / f"logs-{finding}"
        logs.mkdir()
        event = {"type": "result", "session_id": "s1", "cwd": str(wt), "stats": {"input_tokens": 100, "output_tokens": 20}}
        stream = logs / "stream.jsonl"
        stream.write_text(json.dumps(event) + "\n", encoding="utf-8")
        kwargs = dict(claude_projects_dir=r / "none", codex_sessions_dirs=[], gemini_dirs=[logs], max_age_days=None)
        eq(sync_token_logs(sm.connection, **kwargs)["parse_errors"], 0)
        eq(evaluate_task_budget(sm.connection, "demo", "t-s").total_tokens, 120)
        if finding == 3:
          sm.transition_task("demo", "t-s", "archived", source="test")
          sm.create_task(contract)
          eq(sm.connection.execute("SELECT superseded FROM token_turns").fetchone()[0], 1)
        else:
          event["stats"] = {"models": {"gemini-2.5-pro": {"tokens": {"input": 100, "output": 20, "total": 120}}}}
        with stream.open("a", encoding="utf-8") as handle:
          handle.write(json.dumps(event) + "\n")
        eq(sync_token_logs(sm.connection, **kwargs)["parse_errors"], 0)
        eq(evaluate_task_budget(sm.connection, "demo", "t-s").total_tokens, 0 if finding == 3 else 120)
        eq(sm.connection.execute("SELECT SUM(total_tokens) FROM token_turns WHERE session_id='s1'").fetchone()[0], 120)
    with self.subTest(finding=5), TaskStateMachine(r / "ff.db") as sm:
      repo = r / "repo"
      repo.mkdir()
      def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
          "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
          *args], stderr=subprocess.PIPE, text=True).strip()
      self.assertFalse((repo / ".git").exists())
      git("init", "-b", "main")
      git("commit", "--allow-empty", "-m", "Base")
      base = git("rev-parse", "HEAD")
      git("checkout", "-b", "ocx/t-ff")
      git("commit", "--allow-empty", "-m", "A")
      head = git("rev-parse", "HEAD")
      sm.create_task(build_contract(task_id="t-ff", project="demo", repo_root=str(repo), goal="Calibrate",
        branch="ocx/t-ff", base_sha=base))
      save_critic_review(sm.connection, CriticReport("demo", "t-ff", 1, "codex", "m", base, head,
        "changes_requested", (), (), "Fix", 0.1, "2026-12-03"))
      sm.connection.commit()
      for args in (("commit", "--allow-empty", "-m", "B"), ("checkout", "main"),
                   ("merge", "--ff-only", "ocx/t-ff"), ("branch", "-d", "ocx/t-ff")):
        git(*args)
      sm.transition_task("demo", "t-ff", "archived", source="archive_done")
      counts = calibrate_critic(sm.connection)["overall"]
      eq((counts["tn_blocked_failed"], counts["fn_blocked_merged"]), (1, 0))
    with self.subTest(finding=6), TaskStateMachine(r / "merged.db", r / "state.json") as sm:
      for tid, state, source in (("t-f", "failed", "merge"), ("t-n", "needs_you", "queue")):
        sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(r), goal="Merged"))
        for status in ("running", state, "archived"):
          sm.transition_task("demo", tid, status, source=source if status == "archived" else "test")
      score = evaluate_harness_suite(sm.connection, harnesses=["claude"])["scorecard"][0]
      eq((score["n_runs"], score["pass_rate"]), (1, 0.0))
      eq((score["unknown_count"], score["pending_count"]), (0, 1))
      route = suggest_route(sm.connection, candidate_lanes=["claude"], min_parity_runs=0)
      eq((route.metrics["claude"]["n_runs"], route.metrics["claude"]["success_rate"]), (1, 0.0))
      eq((route.metrics["claude"]["unknown_count"], route.metrics["claude"]["pending_count"]), (0, 1))
      sm.create_task(build_contract(task_id="t-close", project="demo", repo_root=str(r), goal="Close"))
      sm.transition_task("demo", "t-close", "running", source="test", herdr_pane_id="w1:p5")
      process_hook_stdin(json.dumps({"hook_event_name": "SessionEnd", "reason": "prompt_input_exit"}),
        env={"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": "t-close", "HERDR_PANE_ID": "w1:p5"},
        db_path=r / "merged.db", state_path=r / "state.json")
      task = next(t for t in json.loads((r / "state.json").read_text())["tasks"] if t["task_id"] == "t-close")
      eq((task["herdr_pane_id"], task["herdr_state"]), (None, "closed"))
  def test_r4_round11_uri_escape_unknown_model_and_container_reconcile(self) -> None:
    from ocx.containers import CONTAINER_RUNTIME_HOME_REL
    from ocx.tokens import _ingest_agy_sqlite_db
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    logs = r / ".gemini"
    (logs / "evil").mkdir(parents=True)
    malicious = logs / "evil%2f..%2f..%2foutside#rw.db"
    _build_synthetic_agy_db(malicious, session_id="safe", cwd=str(r), model="gemini-2.5-flash",
      steps_usage=[(1, 1_700_000_000, 100, 0, 0, 0)])
    outside = r / "outside"
    original = malicious.read_bytes()
    connect = sqlite3.connect
    with self.subTest(finding=1), TaskStateMachine(r / "uri.db") as sm:
      def readonly_connect(database, **kwargs):
        conn = connect(database, **kwargs)
        try:
          with self.assertRaises(sqlite3.OperationalError):
            conn.execute("CREATE TABLE forbidden (value INTEGER)")
        except BaseException:
          conn.close()
          raise
        return conn
      with patch("ocx.tokens.sqlite3.connect", side_effect=readonly_connect):
        self.assertEqual(_ingest_agy_sqlite_db(sm.connection, malicious, "2026-12-04"), (1, 0))
      self.assertFalse(outside.exists())
      self.assertEqual(malicious.read_bytes(), original)
      linked = logs / "linked.db"
      linked.symlink_to(malicious)
      for path in (linked, logs / "missing.db", logs / "evil"):
        self.assertEqual(_ingest_agy_sqlite_db(sm.connection, path, "2026-12-04"), (0, 0))
      result = sync_token_logs(sm.connection, claude_projects_dir=r / "none", codex_sessions_dirs=[],
        gemini_dirs=[logs], max_age_days=None)
      self.assertEqual((result["files_scanned"], result["parse_errors"]), (1, 0))
    high, flash = "gemini-4-hydrogen-high", "gemini-2.5-flash"
    stream = {"type": "result", "session_id": "s1", "stats": {
      "models": {model: {"tokens": {"input": 100}} for model in (high, flash)}}}
    for model, count, expected in (("gemini-unknown", 100, 200), (high, 150, 200), ("unknown", 250, 250)):
      with self.subTest(finding=3, model=model), TaskStateMachine(r / f"unknown-{model}.db") as sm:
        log_dir = r / model
        log_dir.mkdir()
        (log_dir / "stream.jsonl").write_text(json.dumps(stream) + "\n")
        (log_dir / "session-1.json").write_text(json.dumps({"sessionId": "s1", "messages": [
          {"id": "m1", "model": model, "tokens": {"input": count}}]}))
        sync_token_logs(sm.connection, claude_projects_dir=r / "none", codex_sessions_dirs=[],
          gemini_dirs=[log_dir], max_age_days=None)
        self.assertEqual(sm.connection.execute("SELECT SUM(total_tokens) FROM token_turns").fetchone()[0], expected)
    for case, total, second_name, second in (
      ("partial", 1200, "session-1.json", {"sessionId": "s1", "messages": [
        {"id": "m1", "model": "gemini-unknown", "tokens": {"input": 120}}]}),
      ("models", 200, "stream.jsonl", stream),
    ):
      with self.subTest(finding=4, case=case), TaskStateMachine(r / f"container-{case}.db") as sm:
        mount = r / f"mount-{case}"
        log_dir = mount / CONTAINER_RUNTIME_HOME_REL / ".gemini"
        for task, passes in (("t", (("stream.jsonl", {"type": "result", "session_id": "s1",
          "stats": {"input_tokens": total}}), (second_name, second))),
          ("other", (("stream.jsonl", {"type": "result", "session_id": "s1", "stats": {"input_tokens": 50}}),))):
          for name, payload in passes:
            log_dir.mkdir(parents=True)
            (log_dir / name).write_text(json.dumps(payload) + "\n")
            ingest_container_runtime_usage(mount, project="demo", task_id=task, host_worktree=str(r), db_path=sm.db_path)
            self.assertEqual(sm.connection.execute(
              "SELECT SUM(total_tokens) FROM token_turns WHERE task_id='t'").fetchone()[0], total)
            self.assertFalse((mount / CONTAINER_RUNTIME_HOME_REL).exists())
        self.assertEqual(sm.connection.execute("SELECT SUM(total_tokens) FROM token_turns").fetchone()[0], total + 50)
        self.assertEqual({tuple(row) for row in sm.connection.execute(
          "SELECT DISTINCT session_id, project, role, cwd FROM token_turns")}, {("s1", "demo", "executor", str(r))})
        self.assertEqual(sm.connection.execute("SELECT COUNT(DISTINCT session_id) FROM agy_stream_totals").fetchone()[0], 2)
  def test_r4_round12_all_4_astra_edge_cases(self) -> None:
    import tomllib
    from ocx.hooks import process_hook_stdin
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    db, state = r / "round12.db", r / "state.json"
    with TaskStateMachine(db, state) as sm:
      for status, reason in (("needs_you", "Round 3 cap hit"), ("failed", "Stage 1 failed")):
        with self.subTest(finding=1, status=status):
          sm.create_task(build_contract(task_id=status, project="demo", repo_root=str(r), goal="Preserve outcome"))
          sm.transition_task("demo", status, "running", source="test", herdr_pane_id="w1:p5")
          sm.transition_task("demo", status, status, source="test", reason=reason)
          process_hook_stdin(json.dumps({"hook_event_name": "SessionEnd", "reason": "prompt_input_exit"}),
            env={"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": status,
              "HERDR_PANE_ID": "w1:p5"}, db_path=db, state_path=state)
          task = sm.get_task("demo", status)
          self.assertEqual((task.state, task.reason, task.herdr_pane_id, task.herdr_state),
            (status, reason, None, "closed"))
          published = next(t for t in json.loads(state.read_text())["tasks"] if t["task_id"] == status)
          self.assertEqual((published["state"], published["summary"], published["herdr_pane_id"],
            published["herdr_state"]), (status, reason, None, "closed"))
      with self.subTest(finding=2):
        sm.create_task(build_contract(task_id="restart", project="demo", repo_root=str(r), goal="Restart"))
        sm.transition_task("demo", "restart", "running", source="test")
        sm.transition_task("demo", "restart", "ready_to_merge", source="test", herdr_state="closed")
        task = sm.transition_task("demo", "restart", "running", source="test")
        self.assertEqual(task.herdr_state, "working")
        process_hook_stdin(json.dumps({"hook_event_name": "Stop"}),
          env={"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": "restart"},
          db_path=db, state_path=state)
        task = sm.get_task("demo", "restart")
        self.assertEqual((task.state, task.herdr_state), ("ready_to_merge", "done"))
    with self.subTest(finding=3), TaskStateMachine(r / "ff-head.db") as sm:
      repo = r / "repo"
      repo.mkdir()
      def git(*args: str) -> str:
        return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
          "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
          *args], stderr=subprocess.PIPE, text=True).strip()
      git("init", "-b", "main")
      git("commit", "--allow-empty", "-m", "Base")
      base = git("rev-parse", "HEAD")
      git("checkout", "-b", "ocx/t-head")
      git("commit", "--allow-empty", "-m", "A")
      head = git("rev-parse", "HEAD")
      sm.create_task(build_contract(task_id="t-head", project="demo", repo_root=str(repo), goal="Calibrate",
        branch="ocx/t-head", base_sha=base, base_ref="HEAD"))
      save_critic_review(sm.connection, CriticReport("demo", "t-head", 1, "codex", "m", base, head,
        "changes_requested", (), (), "Fix", 0.1, "2026-12-03"))
      sm.connection.commit()
      for args in (("commit", "--allow-empty", "-m", "B"), ("checkout", "main"),
                   ("merge", "--ff-only", "ocx/t-head"), ("branch", "-d", "ocx/t-head")):
        git(*args)
      sm.transition_task("demo", "t-head", "archived", source="archive_done")
      counts = calibrate_critic(sm.connection)["overall"]
      self.assertEqual((counts["tn_blocked_failed"], counts["fn_blocked_merged"]), (1, 0))
    with self.subTest(finding=4):
      home, agents = r / "home", r / "agents"
      (agents / "hooks").mkdir(parents=True)
      (agents / "AGENTS.md").write_text("# Shared contract\n")
      (agents / "hooks/guardrail_dispatch.py").write_text(_realistic_guard_script())
      (agents / "hooks/ocx_hook_bridge.py").write_text("print('{}')\n")
      spec = {"type": "http", "url": "https://example.invalid/mcp", "headers": {
        "Authorization": "Bearer ${TOK}", "X-Key": "${KEY}", "X-Static": "1"}}
      (agents / "mcp.json").write_text(json.dumps({"mcpServers": {"api": spec}}))
      sync_harnesses(home_dir=home, agents_dir=agents)
      config = home / ".codex/config.toml"
      entry = tomllib.loads(config.read_text())["mcp_servers"]["api"]
      self.assertEqual(entry, {"url": spec["url"], "bearer_token_env_var": "TOK",
        "env_http_headers": {"X-Key": "KEY"}, "http_headers": {"X-Static": "1"}})
      def doctor():
        return run_harness_doctor(home_dir=home, agents_dir=agents,
          which_fn=lambda name: "/usr/bin/true" if name == "pitloop" else None)
      report = doctor()
      self.assertTrue(report["healthy"], report["checks"])
      for harness in ("claude", "codex", "agy"):
        self.assertTrue(report["harnesses"][harness]["mcp_parity_ok"])
      config.write_text(config.read_text().replace('[mcp_servers.api.http_headers]\n',
        '[mcp_servers.api.http_headers]\nAuthorization = "Bearer ${TOK}"\n'))
      self.assertEqual(tomllib.loads(config.read_text())["mcp_servers"]["api"]["http_headers"]["Authorization"],
        "Bearer ${TOK}")
      report = doctor()
      self.assertFalse(report["healthy"])
      self.assertFalse(report["harnesses"]["codex"]["mcp_parity_ok"])
  def test_r4_round12_head_reflog_fallback_skips_checkouts(self) -> None:
    from ocx.evals import _resolve_git_merged_tip
    repo = Path(self.enterContext(tempfile.TemporaryDirectory()))
    def git(*args: str) -> str:
      return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
        "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
        *args], stderr=subprocess.PIPE, text=True).strip()
    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "Base")
    base, tree = git("rev-parse", "HEAD"), git("rev-parse", "HEAD^{tree}")
    # Build task commits without recording them as commits on the main HEAD reflog.
    head = git("commit-tree", tree, "-p", base, "-m", "A")
    fix = git("commit-tree", tree, "-p", head, "-m", "B")
    git("branch", "ocx/t-head", fix)
    git("checkout", "--detach", head)
    git("checkout", "main")
    git("merge", "--ff-only", "ocx/t-head")
    git("branch", "-d", "ocx/t-head")
    git("commit", "--allow-empty", "-m", "Later unrelated work")
    for ref in ("main", "refs/heads/main", "HEAD"):
      with self.subTest(ref=ref):
        self.assertEqual(_resolve_git_merged_tip(repo, "ocx/t-head", ref, base, [(1.0, head)]), fix)
    (repo / ".git/logs/refs/heads/main").unlink()
    for detached in (False, True):
      with self.subTest(detached=detached):
        if detached:
          git("checkout", "--detach", "HEAD")
        self.assertEqual(_resolve_git_merged_tip(repo, "ocx/t-head", "HEAD", base, [(1.0, head)]), fix)
  def test_r4_round12_codex_header_translation_and_env_probe(self) -> None:
    from unittest.mock import MagicMock
    from ocx.doctor import _mcp_entry_matches_canonical, _probe_mcp_server
    from ocx.harness_sync import _canonical_to_codex_mcp_dict
    url = "https://example.invalid/mcp"
    for bearer, key in (("Bearer ${TOK}", "${KEY}"), (" Bearer $TOK ", " $KEY ")):
      with self.subTest(bearer=bearer):
        spec = {"url": url, "bearer_token_env_var": " EXPLICIT ",
          "http_headers": {"authorization": bearer, "X-Key": key, "X-Static": 1},
          "env_http_headers": {"X-Other": "OTHER"}}
        expected = {"url": url, "bearer_token_env_var": "EXPLICIT",
          "http_headers": {"X-Static": "1"}, "env_http_headers": {"X-Key": "KEY", "X-Other": "OTHER"}}
        self.assertEqual(_canonical_to_codex_mcp_dict(spec), expected)
        self.assertTrue(_mcp_entry_matches_canonical(expected, spec))
        for field in ("url", "bearer_token_env_var", "http_headers", "env_http_headers"):
          with self.subTest(field=field):
            self.assertFalse(_mcp_entry_matches_canonical({k: v for k, v in expected.items() if k != field}, spec))
    self.assertEqual(_canonical_to_codex_mcp_dict({"url": url, "headers": {},
      "http_headers": {"Ignored": "literal"}, "bearer_token_env_var": " "}), {"url": url})
    for value in ("prefix ${TOK}", "${TOK}/suffix"):
      with self.subTest(value=value):
        spec = {"url": url, "headers": {"X-Key": value}}
        with self.assertRaisesRegex(ValueError, "does not support partial env interpolation"):
          _canonical_to_codex_mcp_dict(spec)
        self.assertFalse(_mcp_entry_matches_canonical({"url": url}, spec))
    spec = {"url": url, "env_http_headers": {"X-Key": " KEY "}}
    for env in ({}, {"KEY": " "}):
      with self.subTest(env=env), patch.dict(os.environ, env, clear=True), patch("urllib.request.urlopen") as request:
        self.assertEqual(_probe_mcp_server("api", spec, runner=subprocess.run), (False, "Missing header env var  KEY "))
        request.assert_not_called()
    response = MagicMock(status=200)
    response.read.return_value = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {
      "protocolVersion": "2025-03-26", "capabilities": {}}}).encode()
    with patch.dict(os.environ, {"KEY": " value "}, clear=True), patch("urllib.request.urlopen") as request:
      request.return_value.__enter__.return_value = response
      self.assertEqual(_probe_mcp_server("api", spec, runner=subprocess.run), (True, "HTTP 200"))
      self.assertEqual(dict(request.call_args.args[0].header_items())["X-key"], "value")
  def test_r4_round13_env_headers_reviewed_close_and_tz_cutoff(self) -> None:
    from ocx.budgets import evaluate_task_budget
    from ocx.harness_sync import compile_mcp_entry_for_harness
    from ocx.hooks import process_hook_stdin
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    home, agents, db, state = r / "home", r / "agents", r / "ocx.db", r / "state.json"
    with self.subTest(finding="env headers"):
      (agents / "hooks").mkdir(parents=True)
      (agents / "AGENTS.md").write_text("# Shared contract\n")
      (agents / "hooks/guardrail_dispatch.py").write_text(_realistic_guard_script())
      (agents / "hooks/ocx_hook_bridge.py").write_text("print('{}')\n")
      spec = {"type": "http", "url": "https://example.invalid/mcp", "env_http_headers": {"X-Key": "KEY"}}
      (agents / "mcp.json").write_text(json.dumps({"mcpServers": {"api": spec}}))
      sync_harnesses(home_dir=home, agents_dir=agents)
      expected = {"type": "http", "url": spec["url"], "headers": {"X-Key": "${KEY}"}}
      for harness, path in (("claude", ".claude.json"), ("agy", ".gemini/config/mcp_config.json")):
        self.assertEqual(compile_mcp_entry_for_harness(harness, spec), expected)
        self.assertEqual(json.loads((home / path).read_text())["mcpServers"]["api"], expected)
      doctor = lambda: run_harness_doctor(home_dir=home, agents_dir=agents,
        which_fn=lambda name: "/usr/bin/true" if name == "pitloop" else None)
      self.assertTrue(doctor()["healthy"])
      config = home / ".claude.json"
      doc = json.loads(config.read_text())
      del doc["mcpServers"]["api"]["headers"]
      config.write_text(json.dumps(doc))
      self.assertFalse(doctor()["harnesses"]["claude"]["mcp_parity_ok"])
    with self.subTest(finding="reviewed close"), TaskStateMachine(db, state) as sm:
      sm.create_task(build_contract(task_id="reviewed", project="demo", repo_root=str(r), goal="Keep approval"))
      sm.transition_task("demo", "reviewed", "running", source="test", herdr_pane_id="w1:p5")
      sm.transition_task("demo", "reviewed", "ready_to_merge", source="review", reason="R1 approve", review_rounds=1)
      process_hook_stdin(json.dumps({"hook_event_name": "SessionEnd", "reason": "prompt_input_exit"}),
        env={"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": "reviewed", "HERDR_PANE_ID": "w1:p5"},
        db_path=db, state_path=state)
      task = json.loads(state.read_text())["tasks"][0]
      self.assertEqual((task["state"], task["summary"], task["review_rounds"], task["herdr_pane_id"],
        task["herdr_state"]), ("ready_to_merge", "R1 approve", 1, None, "closed"))
    with self.subTest(finding="UTC cutoff"):
      with TaskStateMachine(db) as sm:
        sm.connection.executemany("INSERT INTO task_events (project,task_id,to_state,source,created_at) "
          "VALUES ('demo','tz','queued','cut',?)", [(ts,) for ts in
          ("2026-12-03T12:00:00+02:00", "2026-12-03T11:00:00Z")])
        for ts in ("2026-12-03T10:30:00Z", "2026-12-03T11:00:00Z", "2026-12-03T11:30:00Z"):
          sm.connection.execute("INSERT INTO token_turns (turn_key,harness,session_id,ts,project,task_id,role,model,total_tokens) "
            "VALUES (?,'claude','s',?,'demo','tz','executor','m',100)", (ts, ts))
          sm.connection.execute("INSERT INTO verifications (project,task_id,base_sha,head_sha,passed,checks_json,created_at) "
            "VALUES ('demo','tz','base','head',1,'[]',?)", (ts,))
          sm.connection.execute("INSERT INTO critic_reviews "
            "(project,task_id,round_num,reviewer,model,base_sha,head_sha,verdict,summary,created_at) "
            "VALUES ('demo','tz',1,'codex','m','base','head','approve','OK',?)", (ts,))
        sm.connection.commit()
        self.assertEqual(evaluate_task_budget(sm.connection, "demo", "tz").total_tokens, 200)
      with TaskStateMachine(db) as sm:
        for table, timestamp in (("token_turns", "ts"), ("verifications", "created_at"), ("critic_reviews", "created_at")):
          self.assertEqual([row[0] for row in sm.connection.execute(
            f"SELECT superseded FROM {table} WHERE task_id='tz' ORDER BY {timestamp}")], [1, 0, 0])
        self.assertEqual(evaluate_task_budget(sm.connection, "demo", "tz").total_tokens, 200)
  def test_r4_round14_all_4_astra_edge_cases(self) -> None:
    from ocx.budgets import evaluate_task_budget
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    repo, db, state, logs = r / "repo", r / "ocx.db", r / "state.json", r / "logs"
    repo.mkdir()
    logs.mkdir()
    eq = self.assertEqual
    def git(*args: str) -> str:
      return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
        "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
        *args], stderr=subprocess.PIPE, text=True).strip()
    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "Base")
    base = git("rev-parse", "HEAD")
    args = ["--db", str(db), "--state-out", str(state), "cut", "retry", "--project", "demo",
      "--repo", str(repo), "--goal", "Retry safely"]
    with self.subTest(finding=1), patch("ocx.cli.ensure_claude_worktree_trusted"):
      with patch.object(TaskStateMachine, "publish_state", side_effect=OSError("publish failed")):
        eq(self._run_cli(args)[0], 1)
      with TaskStateMachine(db) as sm:
        eq((sm.list_tasks(), sm.get_events("demo", "retry")), ([], []))
      self.assertFalse((repo / ".claude/worktrees/retry").exists())
      eq(self._run_cli(args)[0], 0)
      with TaskStateMachine(db) as sm:
        eq((sm.find_task("retry").state, len(sm.get_events("demo", "retry"))), ("queued", 1))
    kwargs = dict(claude_projects_dir=r / "none", codex_sessions_dirs=[], gemini_dirs=[logs], max_age_days=None)
    with self.subTest(finding=2), TaskStateMachine(r / "tokens.db") as sm:
      cwd = str(r / "workspace/projects/demo/.claude/worktrees/usage")
      stream = {"type": "result", "session_id": "s", "cwd": cwd, "model": "gemini-2.5-pro",
        "stats": {"input_tokens": 170, "output_tokens": 50, "reasoning_tokens": 50, "total_tokens": 220}}
      (logs / "stream.jsonl").write_text(json.dumps(stream) + "\n")
      transcript = {"sessionId": "s", "cwd": cwd, "messages": [{"id": "m", "model": stream["model"],
        "tokens": {"input": 20, "cached": 150, "output": 0, "total": 170}}]}
      for output, residual in ((0, 50), (50, 0)):
        transcript["messages"][0]["tokens"].update(output=output, total=170 + output)
        (logs / "session-s.json").write_text(json.dumps(transcript))
        eq(sync_token_logs(sm.connection, **kwargs)["parse_errors"], 0)
        rows = sm.connection.execute("SELECT output_tokens,reasoning_tokens,total_tokens FROM token_turns WHERE turn_key LIKE 'agy-stream:%'").fetchall()
        eq(sum(row[2] for row in rows), residual)
        self.assertTrue(all(row[1] <= row[0] for row in rows))
        eq(evaluate_task_budget(sm.connection, "demo", "usage").total_tokens, 220)
    with self.subTest(finding=3), TaskStateMachine(r / "late.db") as sm:
      sm.connection.executemany("INSERT INTO task_events (project,task_id,to_state,source,created_at) "
        "VALUES ('demo','reuse','queued','cut',?)", [(ts,) for ts in ("2026-12-03T12:00:00+02:00", "2026-12-03T11:00:00Z")])
      for ts in ("2026-12-03T10:30:00Z", "2026-12-03T11:00:00Z"):
        sm.connection.execute("INSERT INTO token_turns (turn_key,harness,session_id,ts,project,task_id,role,model,total_tokens) "
          "VALUES (?,'claude','late',?,'demo','reuse','executor','m',100)", (ts, ts))
      eq(evaluate_task_budget(sm.connection, "demo", "reuse").total_tokens, 100)
      sync_token_logs(sm.connection, **{**kwargs, "gemini_dirs": []})
      eq([row[0] for row in sm.connection.execute("SELECT superseded FROM token_turns ORDER BY ts")], [1, 0])
      eq(evaluate_task_budget(sm.connection, "demo", "reuse").total_tokens, 100)
    for mode in ("--ff-only", "--no-ff", "unmerged"):
      for prior in ("failed", "needs_you"):
        with self.subTest(finding=4, mode=mode, prior=prior), TaskStateMachine(r / f"{mode}-{prior}.db") as sm:
          branch = f"ocx/{mode.strip('-')}-{prior}"
          git("checkout", "-b", branch, "main")
          git("commit", "--allow-empty", "-m", branch)
          git("checkout", "main")
          if mode != "unmerged":
            git("merge", mode, branch, "-m", "Merge task")
          git("branch", "-D", branch)
          sm.create_task(build_contract(task_id="pruned", project="demo", repo_root=str(repo), goal="Merged",
            branch=branch, base_sha=base))
          for status in ("running", prior, "archived"):
            sm.transition_task("demo", "pruned", status, source="archive_done" if status == "archived" else "test")
          # Git merge history cannot upgrade missing durable evidence or a failure.
          expected = (1, 0.0) if prior == "failed" else (0, None)
          for ref in ("main", "refs/heads/main", "HEAD"):
            sm.connection.execute("UPDATE tasks SET base_ref = ?", (ref,))
            score = evaluate_harness_suite(sm.connection, harnesses=["claude"])["scorecard"][0]
            route = suggest_route(sm.connection, candidate_lanes=["claude"], min_parity_runs=0).metrics["claude"]
            eq((score["n_runs"], score["pass_rate"]), expected)
            eq((route["n_runs"], route["success_rate"]), expected)
            eq((score["unknown_count"], route["unknown_count"]), (0, 0))
            eq((score["pending_count"], route["pending_count"]), (int(prior != "failed"),) * 2)
  def test_r4_round15_recut_rollback_reused_branch_and_linked_worktree_reflog(self) -> None:
    from ocx.evals import is_archived_task_merged
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    repo, linked, db = r / "repo", r / "linked", r / "ocx.db"
    repo.mkdir()
    eq = self.assertEqual
    def git(*args: str) -> str:
      return subprocess.check_output(["git", "-C", str(repo), "-c", "user.name=Test", "-c",
        "user.email=test@example.invalid", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
        *args], stderr=subprocess.PIPE, text=True).strip()
    self.enterContext(patch.dict(os.environ, {"GIT_COMMITTER_DATE": "2026-12-03T12:00:00Z"}))
    git("init", "-b", "main")
    git("commit", "--allow-empty", "-m", "Base")
    base = git("rev-parse", "HEAD")
    with TaskStateMachine(db) as sm:
      sm.create_task(build_contract(task_id="t-recut", project="demo", repo_root=str(repo), goal="Retry"))
      save_critic_review(sm.connection, CriticReport("demo", "t-recut", 1, "codex", "m", base, base,
        "approve", (), (), "OK", 0.1, "2026-12-03"))
      sm.connection.commit()
      sm.transition_task("demo", "t-recut", "archived", source="test")
      events = sm.get_events("demo", "t-recut")
    args = ["--db", str(db), "--state-out", str(r / "state.json"), "cut", "t-recut", "--project",
      "demo", "--repo", str(repo), "--goal", "Retry"]
    with patch("ocx.cli.ensure_claude_worktree_trusted"):
      with patch.object(TaskStateMachine, "publish_state", side_effect=OSError("publish failed")):
        eq(self._run_cli(args)[0], 1)
      self.assertFalse((repo / ".claude/worktrees/t-recut").exists())
      with TaskStateMachine(db) as sm:
        eq((sm.find_task("t-recut").state, sm.get_events("demo", "t-recut")), ("archived", events))
        eq(sm.connection.execute("SELECT superseded FROM critic_reviews").fetchone()[0], 0)
      eq(self._run_cli(args)[0], 0)
    with TaskStateMachine(db) as sm:
      eq((sm.find_task("t-recut").state, sm.connection.execute(
        "SELECT superseded FROM critic_reviews").fetchone()[0]), ("queued", 1))
    git("checkout", "-b", "ocx/reused")
    git("worktree", "add", str(linked), "main")
    self.assertTrue((linked / ".git").is_file())
    git("commit", "--allow-empty", "-m", "A")
    head = git("rev-parse", "HEAD")
    with TaskStateMachine(r / "linked.db") as sm:
      sm.create_task(build_contract(task_id="reuse", project="demo", repo_root=str(linked), goal="Fix",
        branch="ocx/reused", base_sha=base), now_iso="2026-12-03T11:00:00Z")
      save_critic_review(sm.connection, CriticReport("demo", "reuse", 1, "codex", "m", base, head,
        "changes_requested", (), (), "Fix", 0.1, "2026-12-03T11:01:00Z"))
      sm.connection.commit()
      git("commit", "--allow-empty", "-m", "B")
      git("-C", str(linked), "merge", "--ff-only", "ocx/reused")
      git("checkout", "--detach", "main")
      git("branch", "-d", "ocx/reused")
      sm.transition_task("demo", "reuse", "archived", source="archive_done")
      merged = lambda sha=base, **kw: is_archived_task_merged(str(linked), "ocx/reused", "HEAD", sha, "archive_done", **kw)
      for ref in ("main", "refs/heads/main", "HEAD"):
        sm.connection.execute("UPDATE tasks SET base_ref = ?", (ref,))
        counts = calibrate_critic(sm.connection)["overall"]
        eq((counts["tn_blocked_failed"], counts["fn_blocked_merged"]), (1, 0))
        self.assertTrue(is_archived_task_merged(str(linked), "ocx/reused", ref, base, "archive_done"))
      (repo / ".git/logs/refs/heads/main").unlink()
      eq(calibrate_critic(sm.connection)["overall"]["tn_blocked_failed"], 1)
      sm.connection.execute("INSERT INTO task_events (project,task_id,to_state,source,created_at) "
        "VALUES ('demo','reuse','queued','cut','2026-12-03T12:00:00Z')")
      self.assertTrue(merged(connection=sm.connection, project="demo", task_id="reuse"))
      sm.connection.execute("UPDATE task_events SET created_at='2026-12-03T12:00:03Z' WHERE source='cut'")
      self.assertFalse(merged(connection=sm.connection, project="demo", task_id="reuse"))
      git("branch", "ocx/reused", "HEAD")
      self.assertTrue(merged())
      git("-C", str(linked), "commit", "--allow-empty", "-m", "Advance base")
      new_base = git("-C", str(linked), "rev-parse", "HEAD")
      self.assertFalse(merged(new_base))
      git("branch", "-f", "ocx/reused", new_base)
      git("checkout", "ocx/reused", "--")
      git("commit", "--allow-empty", "-m", "Unmerged reuse")
      git("checkout", "--detach", "main")
      git("branch", "-D", "ocx/reused")
      self.assertFalse(merged(new_base))
  def test_r16_gemini_discovery_is_independent_of_other_roots(self) -> None:
    from ocx.tokens import default_gemini_dirs
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    home = r / "home"
    conversations = home / ".gemini/antigravity-cli/conversations"
    tmp_logs = home / ".gemini/tmp"
    conversations.mkdir(parents=True)
    tmp_logs.mkdir(parents=True)
    _build_synthetic_agy_db(conversations / "session.db", session_id="independent", cwd=str(r),
      model="gemini-2.5-pro", steps_usage=[(1, 1_700_000_000, 100, 0, 0, 0)])
    configured = r / "configured"
    configured.mkdir()
    (configured / "session-override.json").write_text(json.dumps({
      "sessionId": "override", "messages": [{"id": "m1", "tokens": {"input": 200}}],
    }))
    environment = {"OCX_CLAUDE_PROJECTS_DIR": str(r / "no-claude"), "OCX_CODEX_SESSIONS_DIRS": ""}
    with patch.dict(os.environ, environment), patch("ocx.tokens.Path.home", return_value=home):
      os.environ.pop("OCX_GEMINI_DIRS", None)
      self.assertEqual(default_gemini_dirs(), [conversations, tmp_logs])
      overrides = ({}, {"claude_projects_dir": r / "explicit-claude"},
        {"codex_sessions_dirs": []}, {"claude_projects_dir": r / "explicit-claude", "codex_sessions_dirs": []})
      for index, roots in enumerate(overrides):
        for mode, expected in (("default", 100), ("configured", 200), ("empty-env", 0),
          ("empty-list", 0), ("empty-tuple", 0)):
          with self.subTest(roots=roots, mode=mode), TaskStateMachine(r / f"{index}-{mode}.db") as sm:
            kwargs = dict(roots)
            os.environ.pop("OCX_GEMINI_DIRS", None)
            if mode == "configured":
              os.environ["OCX_GEMINI_DIRS"] = str(configured)
              self.assertEqual(default_gemini_dirs(), [configured])
            elif mode == "empty-env":
              os.environ["OCX_GEMINI_DIRS"] = ""
              self.assertEqual(default_gemini_dirs(), [])
            elif mode in ("empty-list", "empty-tuple"):
              os.environ["OCX_GEMINI_DIRS"] = str(configured)
              kwargs["gemini_dirs"] = [] if mode == "empty-list" else ()
            result = sync_token_logs(sm.connection, max_age_days=None, **kwargs)
            self.assertEqual(result, {"files_scanned": int(expected > 0),
              "turns_upserted": int(expected > 0), "parse_errors": 0})
            self.assertEqual(sm.connection.execute(
              "SELECT COALESCE(SUM(total_tokens), 0) FROM token_turns").fetchone()[0], expected)

  def test_r16_budget_sync_accepts_gemini_roots_and_environment(self) -> None:
    from ocx.budgets import BudgetExceededError, enforce_task_budget, sync_budget_tokens
    from ocx.schema import BudgetSpec
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    logs = r / ".gemini/tmp"
    logs.mkdir(parents=True)
    (logs / "session-budget.json").write_text(json.dumps({
      "sessionId": "budget", "cwd": str(r / "demo/.claude/worktrees/owner"),
      "messages": [{"id": "m1", "model": "gemini-2.5-pro", "tokens": {"input": 200}}],
    }))
    environment = {"OCX_CLAUDE_PROJECTS_DIR": str(r / "no-claude"),
      "OCX_CODEX_SESSIONS_DIR": str(r / "no-codex"), "OCX_CODEX_SESSIONS_DIRS": ""}
    cases = (("env-only", None), ("default", None), ("path", logs), ("string", str(logs)),
      ("list", [logs]), ("tuple", (logs,)), ("empty", []))
    for mode, directories in cases:
      with self.subTest(mode=mode), patch.dict(os.environ, environment), \
          patch("ocx.tokens.Path.home", return_value=r), TaskStateMachine(r / f"budget-{mode}.db") as sm:
        # Gemini alone must bypass the existing unittest guard, even without other roots.
        if mode == "env-only":
          os.environ.pop("OCX_CLAUDE_PROJECTS_DIR", None)
          os.environ.pop("OCX_CODEX_SESSIONS_DIR", None)
        os.environ["OCX_GEMINI_DIRS"] = str(logs)
        if mode == "default":
          os.environ.pop("OCX_GEMINI_DIRS")
        elif mode in ("path", "string", "list", "tuple"):
          os.environ["OCX_GEMINI_DIRS"] = str(r / "wrong-gemini")
        sm.create_task(build_contract(task_id="owner", project="demo", repo_root=str(r / "demo"), goal="Budget"))
        sync_budget_tokens(sm.connection, gemini_dirs=directories)
        self.assertEqual(sm.connection.execute("SELECT COUNT(*) FROM token_turns").fetchone()[0],
          0 if mode == "empty" else 1)
        # Delete the imported rows and watermarks so enforcement must discover the logs itself.
        with sm.connection:
          sm.connection.execute("DELETE FROM token_turns")
          sm.connection.execute("DELETE FROM token_watermarks")
        spec = BudgetSpec(enabled=True, max_total_tokens=100)
        if mode == "empty":
          status = enforce_task_budget(sm, "demo", "owner", spec=spec, gemini_dirs=directories)
          self.assertTrue(status.within_budget)
        else:
          with self.assertRaises(BudgetExceededError) as raised:
            enforce_task_budget(sm, "demo", "owner", spec=spec, gemini_dirs=directories)
          self.assertEqual(raised.exception.status.total_tokens, 200)
          self.assertEqual(sm.get_task("demo", "owner").state, "needs_you")

  def test_r16_pane_claim_evicts_previous_tasks_before_owner_archival(self) -> None:
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    with TaskStateMachine(r / "panes.db", r / "state.json") as sm:
      old = "2000-01-01T00:00:00Z"
      for project, task_id in (("demo", "old-question"), ("other", "owner"), ("demo", "unrelated"), ("demo", "owner")):
        sm.create_task(build_contract(task_id=task_id, project=project, repo_root=str(r / project), goal="Pane"))
        pane = "w1:p22" if task_id == "unrelated" else "w1:p21"
        sm.transition_task(project, task_id, "running", source="test", herdr_pane_id=pane, now_iso=old)
        sm.transition_task(project, task_id, "needs_you", source="test", now_iso=old)
      self.assertIsNone(sm.get_task("demo", "old-question").herdr_pane_id)
      self.assertIsNone(sm.get_task("other", "owner").herdr_pane_id)
      self.assertEqual(sm.get_task("demo", "owner").herdr_pane_id, "w1:p21")
      self.assertEqual(sm.get_task("demo", "unrelated").herdr_pane_id, "w1:p22")
      snapshot = json.loads((r / "state.json").read_text())
      self.assertEqual([t["task_id"] for t in snapshot["tasks"] if t["herdr_pane_id"] == "w1:p21"], ["owner"])
      sm.transition_task("demo", "owner", "archived", source="dismiss")
      snapshot = json.loads((r / "state.json").read_text())
      self.assertFalse(any(t["project"] == "demo" and t["task_id"] == "owner" for t in snapshot["tasks"]))
      stale = next(t for t in snapshot["tasks"] if t["task_id"] == "old-question")
      self.assertEqual((stale["last_event_at"], stale["herdr_pane_id"]), (old, None))

  def test_r16_pane_eviction_rolls_back_with_a_failed_transition(self) -> None:
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    with TaskStateMachine(r / "rollback.db", r / "state.json") as sm:
      for task_id in ("previous", "next"):
        sm.create_task(build_contract(task_id=task_id, project="demo", repo_root=str(r), goal="Rollback"))
      sm.transition_task("demo", "previous", "running", source="test", herdr_pane_id="w1:p21")
      before = (r / "state.json").read_bytes()
      with patch.object(sm, "_record_event", side_effect=RuntimeError("event failed")):
        with self.assertRaisesRegex(RuntimeError, "event failed"):
          sm.transition_task("demo", "next", "running", source="test", herdr_pane_id="w1:p21")
      self.assertEqual(sm.get_task("demo", "previous").herdr_pane_id, "w1:p21")
      self.assertIsNone(sm.get_task("demo", "next").herdr_pane_id)
      self.assertEqual((r / "state.json").read_bytes(), before)

  def test_r4_round17_resumed_superseded_session_delayed_hook_pane_and_mcp_jsonrpc(self) -> None:
    from ocx.budgets import BudgetExceededError, enforce_task_budget, evaluate_task_budget
    from ocx.doctor import _is_valid_mcp_init_response
    from ocx.hooks import process_hook_stdin
    from ocx.schema import BudgetSpec
    from ocx.tokens import _ensure_agy_stream_totals
    r = Path(self.enterContext(tempfile.TemporaryDirectory()))
    old_ts, cut_ts = "2026-12-03T12:00:00+02:00", "2026-12-03T11:00:00Z"
    columns = ("input_tokens", "cache_create_tokens", "cache_read_tokens", "output_tokens",
      "reasoning_tokens", "total_tokens")
    for mode in ("flat", "models", "mixed", "mixed-model", "transcript-first", "transcript-other",
        "protobuf", "late-cut", "active-transcript", "model-update", "categories"):
      with self.subTest(usage=mode):
        root = r / mode
        logs = root / "logs"
        logs.mkdir(parents=True)
        repo = root / "demo"
        cwd = str(repo / ".claude/worktrees/t-resume")
        model = "gemini-2.5-pro"
        stream_path = logs / "stream.jsonl"
        def append_stream(total: int, ts: str, *, per_model: bool = False, summary_model: str = model) -> None:
          row = {"type": "result", "session_id": "s-resume", "cwd": cwd, "model": summary_model,
            "timestamp": ts, "stats": {"input_tokens": total, "total_tokens": total}}
          if mode == "categories":
            row["stats"] = {"input_tokens": total * 4 // 10, "cached_tokens": total // 5,
              "output_tokens": total * 3 // 10, "reasoning_tokens": total // 10, "total_tokens": total}
          if per_model:
            row["stats"] = {"models": {summary_model: {"tokens": {"input_tokens": total, "total_tokens": total}}}}
          with stream_path.open("a") as stream:
            stream.write(json.dumps(row) + "\n")
        with TaskStateMachine(root / "ocx.db") as sm:
          # Exercise migration of the pre-ceiling ledger, including repeat migration.
          sm.connection.execute("CREATE TABLE agy_stream_totals (turn_key TEXT PRIMARY KEY, "
            "session_id TEXT NOT NULL, ts TEXT NOT NULL, cwd TEXT, model TEXT NOT NULL, "
            + ", ".join(f"{col} INTEGER NOT NULL" for col in columns) + ")")
          _ensure_agy_stream_totals(sm.connection)
          _ensure_agy_stream_totals(sm.connection)
          info = {row[1]: row for row in sm.connection.execute("PRAGMA table_info(agy_stream_totals)")}
          self.assertTrue(all(info[f"sup_{col}"][3:5] == (1, "0") for col in columns))
          sm.connection.commit()
          contract = build_contract(task_id="t-resume", project="demo", repo_root=str(repo), goal="Resume")
          sm.create_task(contract, now_iso="2026-12-03T09:00:00Z")
          kwargs = dict(claude_projects_dir=root / "no-claude", codex_sessions_dirs=[],
            gemini_dirs=[logs], max_age_days=None)
          if mode == "protobuf":
            _build_synthetic_agy_db(logs / "session.db", session_id="s-resume", cwd=cwd, model=model,
              steps_usage=[(1, 1796292000, 100, 0, 0, 0)])
          if mode in ("transcript-first", "transcript-other"):
            (logs / "session-s-resume.json").write_text(json.dumps({"sessionId": "s-resume", "cwd": cwd,
              "messages": [{"id": "old", "timestamp": old_ts,
                "model": "gemini-unknown" if mode == "transcript-other" else model, "tokens": {"input": 100}}]}))
          else:
            append_stream(100, old_ts, per_model=mode == "models",
              summary_model="gemini-unknown" if mode in ("mixed-model", "model-update") else model)
          self.assertEqual(sync_token_logs(sm.connection, **kwargs)["parse_errors"], 0)
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "t-resume").total_tokens, 100)
          sm.transition_task("demo", "t-resume", "archived", source="test", now_iso="2026-12-03T10:30:00Z")
          sm.create_task(contract, now_iso=cut_ts)
          if mode == "late-cut":
            # Simulate historical usage first discovered after the second cut.
            sm.connection.execute("DELETE FROM token_turns")
            sm.connection.execute("DELETE FROM token_watermarks")
            sm.connection.execute("DELETE FROM agy_stream_totals")
            sm.connection.commit()
          self.assertEqual(sync_token_logs(sm.connection, **kwargs)["parse_errors"], 0)
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "t-resume").total_tokens, 0)
          if mode == "late-cut":
            self.assertEqual(sm.connection.execute("SELECT sup_total_tokens FROM agy_stream_totals").fetchone()[0], 100)
          if mode in ("mixed", "mixed-model"):
            append_stream(100, old_ts, per_model=True)
          per_model = mode in ("models", "mixed", "mixed-model")
          append_stream(1_000_100, "2026-12-03T11:05:00Z", per_model=per_model)
          self.assertEqual(sync_token_logs(sm.connection, **kwargs)["parse_errors"], 0)
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "t-resume").total_tokens, 1_000_000)
          rows = sm.connection.execute("SELECT turn_key, ts, total_tokens, superseded FROM token_turns").fetchall()
          self.assertEqual(sum(row[2] for row in rows if row[3]), 100)
          self.assertEqual(sum(row[2] for row in rows if not row[3]), 1_000_000)
          self.assertTrue(all(row[1] == "2026-12-03T11:05:00Z" for row in rows if not row[3]))
          if mode not in ("transcript-first", "transcript-other", "protobuf"):
            self.assertTrue(any(row[0].endswith("#sup") and row[1] == old_ts and row[2] == 100 for row in rows))
          with self.assertRaises(BudgetExceededError) as raised:
            enforce_task_budget(sm, "demo", "t-resume", spec=BudgetSpec(enabled=True, max_total_tokens=500_000),
              claude_projects_dir=root / "no-claude", codex_sessions_dir=[], gemini_dirs=[logs])
          self.assertEqual(raised.exception.status.total_tokens, 1_000_000)
          # Equal totals keep the later UTC instant, regardless of lexical order.
          append_stream(1_000_100, "2026-12-03T11:06:00Z", per_model=per_model)
          append_stream(1_000_100, "2026-12-03T12:01:00+02:00", per_model=per_model)
          append_stream(100, "2026-12-03T11:07:00Z", per_model=per_model)
          sync_token_logs(sm.connection, **kwargs)
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "t-resume").total_tokens, 1_000_000)
          self.assertEqual(sm.connection.execute("SELECT DISTINCT ts FROM token_turns "
            "WHERE COALESCE(superseded, 0) = 0").fetchall()[0][0], "2026-12-03T11:06:00Z")
          if mode == "active-transcript":
            (logs / "session-s-resume.json").write_text(json.dumps({"sessionId": "s-resume", "cwd": cwd,
              "messages": [{"id": "new", "timestamp": "2026-12-03T11:04:00Z", "model": model,
                "tokens": {"input": 200_000}}]}))
            sync_token_logs(sm.connection, **kwargs)
            self.assertEqual(evaluate_task_budget(sm.connection, "demo", "t-resume").total_tokens, 1_000_000)
          sm.transition_task("demo", "t-resume", "archived", source="test", now_iso="2026-12-03T11:09:00Z")
          sm.create_task(contract, now_iso="2026-12-03T11:10:00Z")
          sync_token_logs(sm.connection, **kwargs)
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "t-resume").total_tokens, 0)
          append_stream(1_200_100, "2026-12-03T11:15:00Z", per_model=per_model)
          sync_token_logs(sm.connection, **kwargs)
          sync_token_logs(sm.connection, **kwargs)
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "t-resume").total_tokens, 200_000)
          self.assertEqual(sm.connection.execute("SELECT SUM(total_tokens) FROM token_turns "
            "WHERE COALESCE(superseded, 0) = 1").fetchone()[0], 1_000_100)
          if mode == "categories":
            for superseded, total in ((0, 200_000), (1, 1_000_100)):
              counts = sm.connection.execute("SELECT " + ", ".join(f"SUM({col})" for col in columns)
                + " FROM token_turns WHERE superseded = ?", (superseded,)).fetchone()
              self.assertEqual(tuple(counts), (total * 4 // 10, 0, total // 5, total * 4 // 10,
                total // 10, total))

    for archived in (False, True):
      with self.subTest(archived_owner=archived):
        db, state = r / f"panes-{archived}.db", r / f"state-{archived}.json"
        with TaskStateMachine(db, state) as sm:
          for tid in ("task-a", "task-b"):
            sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(r), goal="Pane"))
            sm.transition_task("demo", tid, "running", source="run:pool", herdr_pane_id="w1:p21")
          self.assertIsNone(sm.get_task("demo", "task-a").herdr_pane_id)
          if archived:
            sm.transition_task("demo", "task-b", "archived", source="test")
          for payload, expected in (({"hook_event_name": "Notification", "notification_type": "permission_prompt"},
              "waiting for permission"), ({"hook_event_name": "Stop"}, "executor turn finished")):
            action = process_hook_stdin(json.dumps(payload), env={"OCX_ROLE": "executor", "OCX_PROJECT": "demo",
              "OCX_TASK_ID": "task-a", "HERDR_PANE_ID": "w1:p21"}, db_path=db, state_path=state)
            self.assertEqual(action.reason, expected)
            self.assertIsNone(sm.get_task("demo", "task-a").herdr_pane_id)
            self.assertEqual(sm.get_task("demo", "task-b").herdr_pane_id, "w1:p21")
            snapshot = {t["task_id"]: t for t in json.loads(state.read_text())["tasks"]}
            self.assertIsNone(snapshot["task-a"]["herdr_pane_id"])
            if archived:
              self.assertNotIn("task-b", snapshot)
            else:
              self.assertEqual(snapshot["task-b"]["herdr_pane_id"], "w1:p21")
          # Authoritative claims still replace the previous holder.
          sm.transition_task("demo", "task-a", "running", source="test", herdr_pane_id="w1:p21")
          self.assertIsNone(sm.get_task("demo", "task-b").herdr_pane_id)
          sm.transition_task("demo", "task-a", "ready_to_merge", source="test", herdr_state="closed")
          for source in ("claude_hook", "hook:delayed", "other_hook"):
            sm.transition_task("demo", "task-a", "ready_to_merge", source=source, herdr_pane_id="w1:p21")
            self.assertIsNone(sm.get_task("demo", "task-a").herdr_pane_id)
            self.assertEqual(sm.get_task("demo", "task-a").herdr_state, "closed")
          # Archived tasks can inherit a free pane, but cannot inherit an occupied pane.
          sm.transition_task("demo", "task-a", "running", source="test", herdr_pane_id="w1:p21")
          sm.transition_task("demo", "task-a", "archived", source="test")
          sm.reopen_task("demo", "task-a")
          self.assertEqual(sm.get_task("demo", "task-a").herdr_pane_id, "w1:p21")
          sm.transition_task("demo", "task-a", "archived", source="test")
          sm.reopen_task("demo", "task-b", herdr_pane_id="w1:p21") if archived else sm.transition_task(
            "demo", "task-b", "running", source="test", herdr_pane_id="w1:p21")
          # Model an older database that retained duplicate archived pane metadata.
          with sm.connection:
            sm.connection.execute("UPDATE tasks SET herdr_pane_id='w1:p21' WHERE task_id='task-a'")
          sm.reopen_task("demo", "task-a")
          self.assertIsNone(sm.get_task("demo", "task-a").herdr_pane_id)
          self.assertEqual(sm.get_task("demo", "task-b").herdr_pane_id, "w1:p21")
          sm.transition_task("demo", "task-a", "archived", source="test")
          sm.reopen_task("demo", "task-a", herdr_pane_id="w1:p21")
          self.assertEqual(sm.get_task("demo", "task-a").herdr_pane_id, "w1:p21")
          self.assertIsNone(sm.get_task("demo", "task-b").herdr_pane_id)

    for started_pane in (None, "", "w1:p22"):
      with self.subTest(batch_cut_started_pane=started_pane):
        with TaskStateMachine(r / f"batch-{started_pane}.db") as sm:
          for tid in ("previous", "next"):
            sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(r), goal="Pane"),
              now_iso="2026-12-03T09:00:00Z")
          sm.transition_task("demo", "previous", "running", source="test", herdr_pane_id="w1:p21",
            now_iso="2026-12-03T09:01:00Z")
          sm.transition_task("demo", "previous", "ready_to_merge", source="test",
            now_iso="2026-12-03T09:04:00Z")
          sm.transition_task("demo", "previous", "archived", source="test",
            now_iso="2026-12-03T09:05:00Z")
          if started_pane is None:
            self.assertEqual(sm.get_task("demo", "next").state, "queued")
            self.assertIsNone(sm.get_task("demo", "next").started_at)
          else:
            sm.transition_task("demo", "next", "running", source="test", herdr_pane_id=started_pane,
              now_iso="2026-12-03T09:10:00Z")
          task = sm.transition_task("demo", "next", "running", source="claude_hook", herdr_pane_id="w1:p21",
            now_iso="2026-12-03T09:10:00Z")
          self.assertEqual(task.herdr_pane_id, "w1:p21")
          self.assertEqual(task.started_at, "2026-12-03T09:10:00Z")
          self.assertIsNone(sm.get_task("demo", "previous").herdr_pane_id)

    valid = {"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-03-26", "capabilities": {}}}
    invalid = [[], {"result": valid["result"]}]
    invalid.extend({**valid, "id": value} for value in (999, "1", True, None))
    invalid.extend({**valid, "jsonrpc": value} for value in (None, "1.0", 2.0))
    invalid.append({key: value for key, value in valid.items() if key != "jsonrpc"})
    for field, values in (("protocolVersion", (None, "", "  ", 1)),
        ("capabilities", (None, [], "invalid")), ("serverInfo", ("not-a-dict", {}, {"name": ""}, {"name": " "}, {"name": 1}))):
      invalid.extend({**valid, "result": {**valid["result"], field: value}} for value in values)
    for field in ("protocolVersion", "capabilities"):
      invalid.append({**valid, "result": {k: v for k, v in valid["result"].items() if k != field}})
    invalid.extend(({**valid, "error": {"code": -32600, "message": "Bad request"}},
      {"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": "Bad request"}}))
    for payload in invalid:
      with self.subTest(invalid=payload):
        self.assertFalse(_is_valid_mcp_init_response(json.dumps(payload)))
    for server_info in (None, {"name": "demo", "version": "1"}, "absent"):
      payload = {**valid, "result": dict(valid["result"])}
      if server_info != "absent":
        payload["result"]["serverInfo"] = server_info
      raw = json.dumps(payload)
      for transport in (raw, "startup log\n" + raw + "\n", "event: message\ndata: " + raw + "\n\n"):
        self.assertTrue(_is_valid_mcp_init_response(transport))

  def test_r4_round18_prompt_pool_pricing_dash_herdr_prompt_and_persistent_mcp_stdio(self) -> None:
    from dataclasses import replace
    import sys
    import time
    import warnings
    from ocx.backends import HerdrBackend
    from ocx.budgets import BudgetExceededError, enforce_task_budget, evaluate_task_budget
    from ocx.doctor import _probe_mcp_server
    from ocx.schema import BudgetSpec
    from ocx.tokens import _agy_stream_by_model, _agy_stream_residuals, _normalize_agy_residual
    root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    model = "gemini-4-hydrogen"
    stream = (1_700_000, 0, 0, 500_000, 0, 2_200_000)
    transcript = (200_000, 0, 1_500_000, 0, 0, 1_700_000)
    residual = (0, 0, 0, 500_000, 0, 500_000)
    self.assertEqual(_agy_stream_residuals({model: stream}, {model: transcript}), {model: residual})
    self.assertEqual(_agy_stream_residuals({model: stream}, {"gemini-unknown": transcript}), {model: residual})
    self.assertEqual(_agy_stream_by_model([
      ("flat", "ts", "cwd", model, *stream),
      ("detail", "ts", "cwd", "other", *transcript),
    ], "flat"), {model: residual, "other": transcript})
    # Cache creation, cache reads, and uncached input can describe the same prompt pool.
    for summary, detail, expected in (
      ((10, 0, 0, 5, 2, 15), (0, 4, 6, 0, 0, 10), (0, 0, 0, 5, 2, 5)),
      ((0, 4, 6, 5, 2, 15), (10, 0, 0, 0, 0, 10), (0, 0, 0, 5, 2, 5)),
      ((0, 8, 2, 5, 2, 15), (0, 0, 10, 0, 0, 10), (0, 0, 0, 5, 2, 5)),
    ):
      with self.subTest(prompt_pool=summary):
        self.assertEqual(_agy_stream_residuals({model: summary}, {model: detail})[model], expected)
    self.assertEqual(_agy_stream_residuals(
      {model: (10, 0, 0, 5, 2, 15), "other": (10, 0, 5, 7, 3, 22)},
      {"unresolved": (0, 0, 20, 5, 2, 25)}),
      {model: (0, 0, 0, 0, 0, 0), "other": (5, 0, 0, 7, 3, 12)})
    for counts, expected in (
      ((1_500_000, 0, 0, 500_000, 0, 500_000), residual),
      ((20, 7, 6, 5, 8, 15), (0, 5, 5, 5, 5, 15)),
      ((1, 1, 1, 5, 2, 15), (1, 1, 1, 12, 2, 15)),
      ((-1, -2, -3, 20, 30, 10), (0, 0, 0, 10, 10, 10)),
      ((1, 2, 3, 4, 5, -1), (0, 0, 0, 0, 0, 0)),
    ):
      with self.subTest(normalize=counts):
        self.assertEqual(_normalize_agy_residual(counts), expected)

    for split in (False, True):
      with self.subTest(superseded_split=split):
        case = root / f"usage-{split}"
        logs = case / "logs"
        logs.mkdir(parents=True)
        cwd = str(case / "demo/.claude/worktrees/pricing")
        old_ts, new_ts = "2026-12-03T10:00:00Z", "2026-12-03T11:05:00Z"
        def append_summary(multiplier: int, ts: str) -> None:
          with (logs / "stream.jsonl").open("a") as handle:
            handle.write(json.dumps({"type": "result", "session_id": "pricing", "cwd": cwd,
              "model": model, "timestamp": ts, "stats": {"input_tokens": multiplier * stream[0],
                "output_tokens": multiplier * stream[3], "total_tokens": multiplier * stream[5]}}) + "\n")
        with TaskStateMachine(case / "ocx.db") as sm:
          contract = build_contract(task_id="pricing", project="demo", repo_root=str(case / "demo"), goal="Price")
          sm.create_task(contract, now_iso="2026-12-03T09:00:00Z")
          kwargs = dict(claude_projects_dir=case / "no-claude", codex_sessions_dirs=[],
            gemini_dirs=[logs], max_age_days=None)
          append_summary(1, old_ts)
          sync_token_logs(sm.connection, **kwargs)
          if split:
            sm.transition_task("demo", "pricing", "archived", source="test", now_iso="2026-12-03T10:30:00Z")
            sm.create_task(contract, now_iso="2026-12-03T11:00:00Z")
            sync_token_logs(sm.connection, **kwargs)
            append_summary(2, new_ts)
            sync_token_logs(sm.connection, **kwargs)
          # Transcript cache metadata arrives after the cumulative stream summary.
          timestamps = (old_ts, new_ts) if split else (old_ts,)
          (logs / "session-pricing.json").write_text(json.dumps({"sessionId": "pricing", "cwd": cwd,
            "messages": [{"id": f"turn-{index}", "timestamp": ts, "model": model,
              "tokens": {"input": 200_000, "cached": 1_500_000, "total": 1_700_000}}
              for index, ts in enumerate(timestamps)]}))
          for _ in range(2):
            self.assertEqual(sync_token_logs(sm.connection, **kwargs)["parse_errors"], 0)
            status = evaluate_task_budget(sm.connection, "demo", "pricing")
            self.assertEqual(status.total_tokens, 2_200_000)
            self.assertEqual(status.estimated_cost_usd, 5.70)
          rows = sm.connection.execute("SELECT input_tokens, cache_create_tokens, cache_read_tokens, "
            "output_tokens, reasoning_tokens, total_tokens, superseded FROM token_turns "
            "WHERE turn_key LIKE 'agy-stream:%'").fetchall()
          self.assertEqual(sorted(tuple(row) for row in rows),
            [(*residual, 0), (*residual, 1)] if split else [(*residual, 0)])
          with self.assertRaises(BudgetExceededError) as raised:
            enforce_task_budget(sm, "demo", "pricing", spec=BudgetSpec(enabled=True, max_cost_usd=4.0),
              claude_projects_dir=case / "no-claude", codex_sessions_dir=[], gemini_dirs=[logs])
          self.assertEqual(raised.exception.status.estimated_cost_usd, 5.70)

    templates = {"default": None, "query": ["--query", "{prompt}", "--model", "{model}"],
      "print": ["-p", "{prompt}"], "equals": ["--prompt={prompt}"],
      "positional": ["--read-only", "{prompt}"], "unknown": ["--custom-opt", "{prompt}"],
      "config": ["--config", "{prompt}"]}
    for prompt in ("- bullet 1\n- bullet 2", "- key=value\n- second", "- single bullet"):
      for executor in ("claude", "codex", "agy", *templates):
        with self.subTest(executor=executor, prompt=prompt):
          custom = None
          kind = executor
          if executor in templates:
            kind = "local"
            custom = {kind: {"family": "custom", "executable": "local-cli", "default_model": "m"}}
            if templates[executor] is not None:
              custom[kind]["argv_template"] = templates[executor]
          contract = build_contract(task_id="dash", project="demo", repo_root=str(root), goal="Prompt",
            executor=kind, custom_harnesses=custom)
          plan = get_adapter(kind, custom_harnesses=custom).build_launch_plan(contract, prompt_text=prompt)
          if executor in ("claude", "codex", "agy", "default"):
            self.assertEqual(plan.herdr_prompt_slot, (len(plan.herdr_args) - 1, len(plan.herdr_args)))
          # Also test fallback inference for source-compatible manual LaunchPlan callers.
          for explicit_slot in (True, False):
            current = plan if explicit_slot else replace(plan, herdr_prompt_slot=None)
            calls = []
            def run_herdr(cmd, plan):
              calls.append(cmd)
              return subprocess.CompletedProcess(cmd, 0,
                stdout=json.dumps({"result": {"root_pane": "w1:p1"}}), stderr="")
            backend = HerdrBackend(runner=subprocess.run, env={"HERDR_ENV": "1"})
            with patch.object(backend, "_run", side_effect=run_herdr):
              backend.launch(current, task_id="dash")
            start = next(cmd for cmd in calls if cmd[1:3] == ["agent", "start"])
            start_args = tuple(start[start.index("--") + 1:])
            extract = executor not in ("unknown", "config") and (
              "\n" in prompt or executor in ("claude", "codex", "default", "positional"))
            # Live Codex plans end with an unknown flag (--dangerously-bypass-hook-trust) directly
            # before the prompt. Slot-less inference must keep that ambiguous pair intact (the
            # conservative contract); the explicit slot still extracts the prompt.
            if not explicit_slot and executor == "codex" and plan.herdr_args[-2].startswith("--dangerously-"):
              extract = False
            sent = [cmd[-1] for cmd in calls if cmd[1:3] == ["agent", "prompt"]]
            self.assertEqual(sent, [prompt] if extract else [])
            if extract:
              self.assertFalse(any(prompt in arg for arg in start_args))
              self.assertNotIn("--query", start_args)
              self.assertNotIn("-p", start_args)
            else:
              self.assertEqual(start_args, plan.herdr_args)

    custom = {"local": {"family": "custom", "executable": "local-cli", "default_model": "m",
      "argv_template": ["--model", "{model}", "{prompt}"]}}
    contract = build_contract(task_id="model-prompt", project="demo", repo_root=str(root), goal="Prompt",
      executor="local", custom_harnesses=custom)
    plan = get_adapter("local", custom_harnesses=custom).build_launch_plan(contract, prompt_text="--model")
    self.assertEqual(plan.herdr_args, ("--model", "m", "--model"))
    for explicit_slot in (True, False):
      with self.subTest(model_prompt_slot=explicit_slot):
        current = plan if explicit_slot else replace(plan, herdr_prompt_slot=None)
        calls = []
        def run_model_herdr(cmd, plan):
          calls.append(cmd)
          return subprocess.CompletedProcess(cmd, 0,
            stdout=json.dumps({"result": {"root_pane": "w1:p1"}}), stderr="")
        backend = HerdrBackend(runner=subprocess.run, env={"HERDR_ENV": "1"})
        with patch.object(backend, "_run", side_effect=run_model_herdr):
          backend.launch(current, task_id="model-prompt")
        start = next(cmd for cmd in calls if cmd[1:3] == ["agent", "start"])
        self.assertEqual(tuple(start[start.index("--") + 1:]), ("--model", "m"))
        self.assertEqual([cmd[-1] for cmd in calls if cmd[1:3] == ["agent", "prompt"]], ["--model"])

    valid = json.dumps({"jsonrpc": "2.0", "id": 1,
      "result": {"protocolVersion": "2025-03-26", "capabilities": {}, "serverInfo": {"name": "demo-\u03bb"}}},
      ensure_ascii=False)
    error = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32600, "message": "Invalid"}})
    for mode, output, expected in (
      ("valid", valid, (True, "stdio initialize ok")),
      ("chunked", valid, (True, "stdio initialize ok")),
      ("pretty-multiline", "{boot} starting\n" + json.dumps(json.loads(valid), indent=2),
        (True, "stdio initialize ok")),
      ("malformed", '{"jsonrpc": bad}', (False, "invalid MCP initialize response")),
      ("error", error, (False, "invalid MCP initialize response")),
      ("invalid-result", '{"jsonrpc":"2.0","id":1,"result":{}}', (False, "invalid MCP initialize response")),
      ("silent", None, (False, "stdio timeout")),
      ("stubborn", error, (False, "invalid MCP initialize response")),
      ("eof-zero", None, (False, "invalid MCP initialize response")),
      ("eof-nonzero", None, (False, "exit=7")),
    ):
      with self.subTest(persistent_mcp=mode), warnings.catch_warnings():
        warnings.simplefilter("error", ResourceWarning)
        pid_file = root / f"{mode}.pid"
        code = (
          "import json, os, pathlib, select, signal, sys, time\n"
          f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))\n"
          "request = json.loads(sys.stdin.readline())\n"
          "assert request['method'] == 'initialize'\n"
          # EOF on stdin would make select report readiness before the reply.
          "assert not select.select([sys.stdin], [], [], 0.02)[0]\n"
        )
        if mode == "stubborn":
          code += "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
        if mode == "chunked":
          code += (
            "sys.stderr.write('diagnostic' * 10000); sys.stderr.flush()\n"
            "print('startup log', flush=True)\n"
            f"payload = {valid!r}.encode('utf-8')\n"
            "split = payload.index(b'\\xce') + 1\n"
            "os.write(sys.stdout.fileno(), payload[:split])\n"
            "time.sleep(0.03)\n"
            "os.write(sys.stdout.fileno(), payload[split:])\n"
          )
        elif output is not None:
          code += f"print({output!r}, flush=True)\n"
        code += "sys.exit(0)\n" if mode == "eof-zero" else "sys.exit(7)\n" if mode == "eof-nonzero" else "time.sleep(60)\n"
        started = time.monotonic()
        result = _probe_mcp_server("demo", {"command": sys.executable, "args": ["-c", code]},
          runner=subprocess.run, _stdio_timeout=0.25 if mode in ("silent", "malformed") else 8.0)
        elapsed = time.monotonic() - started
        self.assertEqual(result, expected)
        self.assertLess(elapsed, 3.0)
        with self.assertRaises(ProcessLookupError):
          os.kill(int(pid_file.read_text()), 0)

    def mock_runner(cmd, **kwargs):
      self.assertEqual(kwargs["timeout"], 12)
      self.assertTrue(kwargs["input"].endswith("\n"))
      self.assertTrue(kwargs["capture_output"])
      self.assertTrue(kwargs["text"])
      self.assertEqual(kwargs["env"]["DEMO_VAR"], "value")
      return subprocess.CompletedProcess(cmd, 0, stdout=valid, stderr="")
    self.assertEqual(_probe_mcp_server("mock", {"command": "demo", "env": {"DEMO_VAR": "value"}},
      runner=mock_runner), (True, "stdio initialize ok"))

  def test_r4_round19_resumed_codex_session_streaming_sse_probe_and_closed_hook_fence(self) -> None:
    import http.client
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import threading
    import time
    from unittest.mock import MagicMock
    from ocx.budgets import BudgetExceededError, enforce_task_budget, evaluate_task_budget
    from ocx.containers import CONTAINER_RUNTIME_HOME_REL
    from ocx.doctor import _probe_mcp_server, _read_mcp_http_response
    from ocx.hooks import process_hook_stdin
    from ocx.schema import BudgetSpec
    from ocx.tokens import (
      _ensure_codex_session_totals, _ingest_codex, _reconcile_codex_session,
      _stored_codex_context, _TOKEN_COLUMNS,
    )

    root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    old_ts, cut_ts, new_ts = "2026-12-03T12:00:00+02:00", "2026-12-03T11:00:00Z", "2026-12-03T11:05:00Z"
    model = "gpt-6.2"
    def token_event(total: int, ts: str) -> dict:
      return {"type": "event_msg", "timestamp": ts, "payload": {"type": "token_count",
        "info": {"total_token_usage": {"input_tokens": total, "total_tokens": total}}}}

    for mode in ("host", "container", "legacy", "legacy-split", "late-cut"):
      with self.subTest(codex=mode):
        case = root / mode
        repo = case / "demo"
        cwd = str(repo / ".claude/worktrees/resume")
        db = case / "ocx.db"
        logs = case / "logs"
        logs.mkdir(parents=True)
        sid = "s-legacy" if mode.startswith("legacy") else "s-codex"
        path = logs / ("arbitrary-rollout.jsonl" if mode == "host" else f"{sid}.jsonl")
        header = {"type": "session_meta", "payload": {"id": sid, "cwd": cwd, "model": model}}
        contents = json.dumps(header) + "\n" + json.dumps(token_event(100, old_ts)) + "\n"
        path.write_text(contents)
        kwargs = dict(claude_projects_dir=case / "none", codex_sessions_dirs=[logs],
          gemini_dirs=[], max_age_days=None)
        def sync() -> None:
          if mode == "container":
            runtime_logs = case / "mount" / CONTAINER_RUNTIME_HOME_REL / ".codex/sessions"
            runtime_logs.mkdir(parents=True)
            (runtime_logs / path.name).write_text(path.read_text())
            self.assertGreaterEqual(ingest_container_runtime_usage(case / "mount", project="demo", task_id="resume",
              host_worktree=cwd, db_path=db), 0)
          else:
            self.assertEqual(sync_token_logs(sm.connection, **kwargs)["parse_errors"], 0)
        def append(total: int, ts: str) -> None:
          with path.open("a") as handle:
            handle.write(json.dumps(token_event(total, ts)) + "\n")
        with TaskStateMachine(db) as sm:
          contract = build_contract(task_id="resume", project="demo", repo_root=str(repo), goal="Resume",
            executor="codex", model=model)
          sm.create_task(contract, now_iso="2026-12-03T09:00:00Z")
          sync()
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "resume").total_tokens, 100)
          if mode.startswith("legacy"):
            with sm.connection:
              sm.connection.execute("DROP TABLE codex_session_totals")
          sm.transition_task("demo", "resume", "archived", source="test", now_iso="2026-12-03T10:30:00Z")
          sm.create_task(contract, now_iso=cut_ts)
          if mode == "legacy-split":
            with sm.connection:
              sm.connection.execute("UPDATE token_turns SET turn_key = turn_key || '#sup'")
          if mode == "late-cut":
            with sm.connection:
              for table in ("token_turns", "codex_session_totals", "token_watermarks"):
                sm.connection.execute(f"DELETE FROM {table}")
          sync()
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "resume").total_tokens, 0)
          self.assertEqual(sm.connection.execute("SELECT COUNT(*) FROM token_turns WHERE superseded = 0").fetchone()[0], 0)
          # Repeated sync and direct reconciliation must never latch the baseline twice.
          sync()
          if mode != "container":
            _reconcile_codex_session(sm.connection, sid)
            with sm.connection:
              # Force the watermark fallback to the cumulative context ledger.
              if mode != "host":
                sm.connection.execute("DELETE FROM token_file_contexts")
            self.assertEqual(_stored_codex_context(sm.connection, sid),
              {"session_id": sid, "cwd": cwd, "model": model})
            self.assertEqual(sm.connection.execute("SELECT byte_offset FROM token_watermarks").fetchone()[0],
              len(contents.encode()))
          append(1_000_100, new_ts)
          sync()
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "resume").total_tokens, 1_000_000)
          turns = sm.connection.execute("SELECT turn_key, ts, total_tokens, superseded FROM token_turns").fetchall()
          self.assertEqual(sorted((r[2], r[3]) for r in turns), [(100, 1), (1_000_000, 0)])
          self.assertTrue(any(r[0].endswith("#sup") and r[1] == old_ts for r in turns))
          self.assertTrue(any(r[1] == new_ts and not r[3] for r in turns))
          with self.assertRaises(BudgetExceededError) as raised:
            enforce_task_budget(sm, "demo", "resume", spec=BudgetSpec(enabled=True, max_total_tokens=1_000),
              claude_projects_dir=case / "none", codex_sessions_dir=[] if mode == "container" else [logs],
              gemini_dirs=[])
          self.assertEqual(raised.exception.status.total_tokens, 1_000_000)
          sm.transition_task("demo", "resume", "ready_to_merge", source="test", now_iso=new_ts)
          seed_verified(sm.connection, "demo", "resume")
          self.assertEqual(evaluate_harness_suite(sm.connection, harnesses=["codex"])["scorecard"][0]["mean_tokens"],
            1_000_000)
          self.assertEqual(suggest_route(sm.connection, candidate_lanes=["codex"], min_parity_runs=0)
            .metrics["codex"]["avg_tokens"], 1_000_000)
          append(1_000_100, "2026-12-03T11:06:00Z")
          append(1_000_100, "2026-12-03T12:01:00+02:00")
          append(100, "2026-12-03T11:07:00Z")
          sync()
          self.assertEqual(sm.connection.execute("SELECT ts FROM token_turns WHERE superseded = 0").fetchone()[0],
            "2026-12-03T11:06:00Z")
          sm.transition_task("demo", "resume", "archived", source="test", now_iso="2026-12-03T11:09:00Z")
          sm.create_task(contract, now_iso="2026-12-03T11:10:00Z")
          sync()
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "resume").total_tokens, 0)
          append(1_250_100, "2026-12-03T11:15:00Z")
          sync()
          sync()
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "resume").total_tokens, 250_000)
          self.assertEqual(sm.connection.execute("SELECT total_tokens FROM token_turns WHERE superseded = 1")
            .fetchone()[0], 1_000_100)

    with TaskStateMachine(root / "categories.db") as sm:
      # Migrate an existing cumulative ledger without its six ceiling columns.
      sm.connection.execute("CREATE TABLE codex_session_totals (turn_key TEXT PRIMARY KEY, "
        "session_id TEXT NOT NULL, ts TEXT NOT NULL, cwd TEXT, model TEXT NOT NULL, "
        + ", ".join(f"{col} INTEGER NOT NULL" for col in _TOKEN_COLUMNS) + ")")
      _ensure_codex_session_totals(sm.connection)
      _ensure_codex_session_totals(sm.connection)
      info = {r[1]: r for r in sm.connection.execute("PRAGMA table_info(codex_session_totals)")}
      self.assertTrue(all(info[f"sup_{col}"][3:5] == (1, "0") for col in _TOKEN_COLUMNS))
      context = {"session_id": "pool", "cwd": str(root / "demo/.claude/worktrees/old"), "model": model}
      event = token_event(1_700_000, old_ts)
      event["payload"]["info"]["total_token_usage"]["cached_input_tokens"] = 1_500_000
      _ingest_codex(sm.connection, event, context, old_ts)
      sm.connection.execute("UPDATE token_turns SET superseded = 1")
      # A metadata-only worktree change must leave historical attribution intact.
      new_cwd = str(root / "other/.claude/worktrees/new")
      _ingest_codex(sm.connection, {"type": "turn_context", "payload": {"cwd": new_cwd, "model": "gpt-6.2-pro"}},
        context, new_ts)
      event = token_event(2_200_000, new_ts)
      event["payload"]["info"]["total_token_usage"].update(input_tokens=1_700_000, output_tokens=500_000)
      _ingest_codex(sm.connection, event, context, new_ts)
      self.assertEqual(tuple(sm.connection.execute("SELECT input_tokens, output_tokens, total_tokens, project, task_id "
        "FROM token_turns WHERE superseded = 0").fetchone()), (0, 500_000, 500_000, "other", "new"))
      self.assertEqual(tuple(sm.connection.execute("SELECT ts, cwd, project, task_id FROM token_turns "
        "WHERE superseded = 1").fetchone()), (old_ts, str(root / "demo/.claude/worktrees/old"), "demo", "old"))
      # Context recovery also works with only a historical token row.
      sm.connection.execute("DROP TABLE codex_session_totals")
      sm.connection.execute("DELETE FROM token_turns WHERE superseded = 0")
      self.assertEqual(_stored_codex_context(sm.connection, "pool")["cwd"], str(root / "demo/.claude/worktrees/old"))
      _reconcile_codex_session(sm.connection, "pool")
      self.assertEqual(sm.connection.execute("SELECT COUNT(*) FROM token_turns WHERE superseded = 0").fetchone()[0], 0)

    valid = json.dumps({"jsonrpc": "2.0", "id": 1,
      "result": {"protocolVersion": "2025-03-26", "capabilities": {}}})
    stop_stream = threading.Event()
    class Handler(BaseHTTPRequestHandler):
      protocol_version = "HTTP/1.1"
      def log_message(self, *args):
        pass
      def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        def send(data):
          self.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
          self.wfile.flush()
        try:
          if self.path == "/valid":
            send(("event: message\ndata: " + valid + "\n\n").encode())
          elif self.path == "/error":
            send(b'data: {"jsonrpc":"2.0","id":1,"error":{"code":-32600}}\n\n')
          until = time.monotonic() + 5
          while time.monotonic() < until and not stop_stream.wait(0.02):
            send(b": keepalive\n\n")
        except (BrokenPipeError, ConnectionResetError):
          pass
        self.close_connection = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=lambda: server.serve_forever(poll_interval=0.01), daemon=True)
    thread.start()
    try:
      for path, expected, bound in (("/valid", True, 2.0), ("/keepalive", False, 2.5), ("/error", False, 2.0)):
        with self.subTest(http=path):
          started = time.monotonic()
          result = _probe_mcp_server("stream", {"url": f"http://127.0.0.1:{server.server_port}{path}"},
            runner=subprocess.run, _http_timeout=0.2)
          elapsed = time.monotonic() - started
          self.assertEqual(result[0], expected, result)
          self.assertLess(elapsed, bound)
          if expected:
            self.assertEqual(result, (True, "HTTP 200"))
          elif path == "/keepalive":
            self.assertGreater(elapsed, 0.15)
            self.assertIn("tim", result[1].lower())
          else:
            self.assertEqual(result, (False, "HTTP 200 invalid MCP initialize response"))
    finally:
      stop_stream.set()
      server.shutdown()
      server.server_close()
      thread.join(timeout=1)

    class OpenBody(io.BytesIO):
      def read1(self, size=-1):
        if self.tell() == len(self.getvalue()):
          raise AssertionError("Reader waited for EOF after initialize")
        return super().read1(size)
    class Socket:
      def makefile(self, *args):
        return OpenBody(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n\r\n"
          + ("event: message\ndata: " + valid + "\n\n").encode())
    response = http.client.HTTPResponse(Socket())
    response.begin()
    try:
      self.assertEqual(_read_mcp_http_response(response, timeout=0.2), (True, "HTTP 200"))
    finally:
      response.close()
    response = MagicMock()
    response.status = 200
    response.read.return_value = valid.encode()
    self.assertEqual(_read_mcp_http_response(response), (True, "HTTP 200"))
    response.read.assert_called_once_with(65536)

    db, state = root / "closed.db", root / "state.json"
    env = {"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": "closed", "HERDR_PANE_ID": "w1:p19"}
    def hook(payload):
      return process_hook_stdin(json.dumps(payload), env=env, db_path=db, state_path=state)
    def published(tid="closed"):
      return next(t for t in json.loads(state.read_text())["tasks"] if t["task_id"] == tid)
    with TaskStateMachine(db, state) as sm:
      sm.create_task(build_contract(task_id="closed", project="demo", repo_root=str(root), goal="Close"))
      sm.transition_task("demo", "closed", "running", source="run:herdr", herdr_pane_id="w1:p19", herdr_state="working")
      hook({"hook_event_name": "SessionEnd", "reason": "prompt_input_exit"})
      closed = sm.get_task("demo", "closed")
      snapshot = published()
      self.assertEqual((closed.state, closed.herdr_state, closed.herdr_pane_id), ("ready_to_merge", "closed", None))
      event_count = len(sm.get_events("demo", "closed"))
      for payload in ({"hook_event_name": "Notification", "notification_type": "permission_prompt"},
          {"hook_event_name": "Notification", "notification_type": "elicitation_dialog"},
          {"hook_event_name": "Notification", "notification_type": "idle_prompt", "message": "permission"},
          {"hook_event_name": "Stop"}):
        hook(payload)
        self.assertEqual(sm.get_task("demo", "closed"), closed)
        self.assertEqual(published(), snapshot)
        self.assertEqual(len(sm.get_events("demo", "closed")), event_count)
      format_path = Path(__file__).resolve().parent.parent / "mod/ocx-mod/hooks/format.ts"
      script = ("import fs from 'node:fs'; import { selectAttentionTasks, diffToasts } from "
        + json.dumps(format_path.as_uri()) + "; const state = JSON.parse(fs.readFileSync(0, 'utf8')); "
        "console.log(JSON.stringify({attention: selectAttentionTasks(state.tasks), toasts: diffToasts({}, state.tasks, true).toasts}));")
      result = subprocess.run(["node", "--input-type=module", "-e", script], input=state.read_text(),
        capture_output=True, text=True, check=True)
      output = json.loads(result.stdout)
      self.assertEqual(output["attention"]["urgent"], [])
      self.assertEqual(output["toasts"], [])
      hook({"hook_event_name": "SessionEnd", "reason": "crash"})
      crashed = sm.get_task("demo", "closed")
      self.assertEqual((crashed.state, crashed.herdr_state, crashed.herdr_pane_id), ("failed", "closed", None))
      self.assertEqual(len(sm.get_events("demo", "closed")), event_count + 1)
      restarted = sm.transition_task("demo", "closed", "running", source="run:herdr", herdr_pane_id="w1:p20")
      self.assertEqual((restarted.state, restarted.herdr_state, restarted.herdr_pane_id), ("running", "working", "w1:p20"))
      sm.create_task(build_contract(task_id="owner", project="demo", repo_root=str(root), goal="Own pane"))
      sm.transition_task("demo", "owner", "running", source="run:herdr", herdr_pane_id="w1:p20")
      env["HERDR_PANE_ID"] = "w1:p20"
      evicted = sm.get_task("demo", "closed")
      for reason in ("waiting for permission", "waiting for your answer", "executor idle"):
        self.assertEqual(sm.transition_task("demo", "closed", "needs_you", source="claude_hook",
          reason=reason, herdr_state="blocked", herdr_pane_id="w1:p20"), evicted)
      hook({"hook_event_name": "Notification", "notification_type": "permission_prompt"})
      self.assertEqual(sm.get_task("demo", "closed"), evicted)
      # A non-interactive outcome may land, but cannot claim a live idle worker.
      result = sm.transition_task("demo", "closed", "ready_to_merge", source="claude_hook",
        reason="executor turn finished", herdr_state="idle", herdr_pane_id="w1:p20")
      self.assertEqual((result.state, result.herdr_state, result.herdr_pane_id), ("ready_to_merge", "closed", None))
      self.assertEqual(sm.get_task("demo", "owner").herdr_pane_id, "w1:p20")

  def test_r4_round20_astra_blockers(self) -> None:
    import shlex
    import socket
    import sys
    from unittest.mock import MagicMock
    from ocx.budgets import BudgetExceededError, enforce_task_budget, evaluate_task_budget
    from ocx.cli import _parser
    from ocx.doctor import (_command_target_exists, _mcp_entry_matches_canonical,
      _probe_hook_commands, _probe_mcp_server)
    from ocx.harness_sync import compile_mcp_entry_for_harness, _prune_stale_managed_hooks
    from ocx.hooks import classify_claude_hook, process_hook_stdin
    from ocx.schema import BudgetSpec
    from ocx.tokens import _agy_stream_residuals
    root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    # Stock Gemini uses a separate config surface and preserves user settings.
    home = root / "home with spaces"
    agents = home / ".agents"
    (agents / "hooks").mkdir(parents=True)
    (agents / "AGENTS.md").write_text("# Shared contract\n")
    for name in ("portable", "ocx-mod", ".hidden"):
      (agents / "skills" / name).mkdir(parents=True)
      (agents / "skills" / name / "SKILL.md").write_text(name)
    for name in ("extra", "synced"):
      (home / ".claude/skills" / name).mkdir(parents=True)
    staff = home / ".claude/general-staff.md"
    staff.write_text("Staff rules\n")
    friction = home / ".claude/context/friction-rules.md"
    friction.parent.mkdir()
    friction.write_text("Friction rules\n")
    gd = agents / "hooks/guardrail_dispatch.py"
    gd.write_text(
      "import json, sys\n"
      "p = json.load(sys.stdin)\n"
      "assert sys.argv[1:] == ['--harness', 'agy']\n"
      "assert p['hook_event_name'] == 'BeforeTool'\n"
      "t = p['toolCall']\n"
      "if p['tool_name'] == 'run_shell_command':\n"
      "    assert t['name'] == 'run_command'\n"
      "    value = t['args']['CommandLine']\n"
      "else:\n"
      "    assert t['name'] == 'write_file'\n"
      "    value = t['args']['TargetFile']\n"
      "    assert value == t['args']['file_path']\n"
      "assert p['cwd']\n"
      "bad = ('reset --' + 'hard') in value or 'doctor-probe-pkg' in value\n"
      "print(json.dumps({'decision': 'deny' if bad else 'allow'}))\n")
    ocx = home / "fake ocx"
    ocx.write_text(f"#!{sys.executable}\nimport json, os, sys\n"
      "assert sys.argv[1:] == ['hook-event']\n"
      "with open(os.environ['BRIDGE_CAPTURE'], 'w') as f: json.dump(json.load(sys.stdin), f)\n")
    ocx.chmod(0o755)
    gem_dir = home / ".gemini"
    gem_dir.mkdir()
    md = gem_dir / "GEMINI.md"
    md.write_text("My existing instructions\n")
    gh = gem_dir / "hooks/ocx_gemini_hook.py"
    gh.parent.mkdir()
    gh.write_text("# obsolete bridge\n")
    settings_path = gem_dir / "settings.json"
    settings_path.write_text(json.dumps({"theme": "user", "mcpServers": {"user": {"command": "local"}},
      "hooks": {"BeforeTool": [{"matcher": "*", "hooks": [
        {"command": "echo '{\"user-hook\":true}'"},
        {"command": "python3 /missing/ocx_gemini_hook.py --guardrail /missing/guardrail_dispatch.py"},
        {"command": f"{shlex.quote(sys.executable)} {shlex.quote(str(gh))} --guardrail /missing/guardrail_dispatch.py"}]}]}}))
    canonical = {"type": "http", "url": "http://localhost/example", "http_headers": {"X-Static": "value"},
      "env_http_headers": {"X-Env": "HEADER_ENV"}, "bearer_token_env_var": "MCP_TOKEN"}
    (agents / "mcp.json").write_text(json.dumps({"mcpServers": {"remote": canonical}}))
    opts = dict(home_dir=home, agents_dir=agents, harnesses=("gemini",),
      python_bin=sys.executable, ocx_bin=str(ocx))
    before = settings_path.read_bytes()
    sync_harnesses(**opts, dry_run=True)
    self.assertEqual(settings_path.read_bytes(), before)
    self.assertFalse((gem_dir / "skills").exists())
    sync_harnesses(**opts)
    self.assertFalse((gem_dir / "config").exists())
    self.assertFalse((home / ".claude/settings.json").exists())
    self.assertEqual(md.read_text(), f"@{agents / 'AGENTS.md'}\n@{friction}\n\nMy existing instructions\n")
    self.assertNotIn("Staff rules", md.read_text())
    self.assertNotIn("general-staff.md", md.read_text())
    self.assertEqual((gem_dir / "skills/portable").resolve(), (agents / "skills/portable").resolve())
    self.assertEqual((gem_dir / "skills/extra").resolve(), (home / ".claude/skills/extra").resolve())
    for name in ("ocx-mod", ".hidden", "synced"):
      self.assertFalse((gem_dir / "skills" / name).exists())
    settings = json.loads(settings_path.read_text())
    self.assertEqual(settings["theme"], "user")
    self.assertEqual(settings["mcpServers"]["user"], {"command": "local"})
    self.assertNotIn("/missing/", settings_path.read_text())
    self.assertIn("user-hook", settings_path.read_text())
    remote = settings["mcpServers"]["remote"]
    self.assertEqual(remote, {"httpUrl": canonical["url"], "headers": {
      "X-Static": "value", "X-Env": "${HEADER_ENV}", "Authorization": "Bearer ${MCP_TOKEN}"}})
    for event in ("BeforeTool", "AfterAgent", "Notification", "SessionEnd"):
      managed = settings["hooks"][event][-1]
      hook = managed["hooks"][0]
      self.assertEqual(hook["timeout"], 10000 if event == "BeforeTool" else 5000)
      self.assertEqual(hook["type"], "command")
      if event != "BeforeTool":
        self.assertEqual(managed["matcher"], "*")
    files_before = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
    sync_harnesses(**opts)
    self.assertEqual(files_before, {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()})
    for event in ("BeforeTool", "AfterAgent", "Notification", "SessionEnd"):
      settings["hooks"][event][-1]["hooks"][0]["timeout"] = 5
    settings_path.write_text(json.dumps(settings))
    sync_harnesses(**opts)
    settings = json.loads(settings_path.read_text())
    self.assertEqual(settings_path.read_bytes(), files_before[Path(".gemini/settings.json")])
    for command in ("harness-sync", "doctor"):
      self.assertEqual(_parser().parse_args([command]).harnesses, "claude,codex,agy,gemini")
    # The stock CLI target and Antigravity target can coexist without overwriting each other.
    sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("agy",), python_bin=sys.executable)
    self.assertEqual(settings_path.read_bytes(), files_before[Path(".gemini/settings.json")])
    self.assertIn("@[Global Agent Contract]", (gem_dir / "config/GEMINI.md").read_text())
    report = run_harness_doctor(home_dir=home, agents_dir=agents, harnesses=("gemini",), which_fn=lambda _: sys.executable)
    self.assertTrue(report["harnesses"]["gemini"]["passed"], report)
    for drift in ({"url": remote["httpUrl"], "headers": remote["headers"]},
        {**remote, "url": remote["httpUrl"]}, {**remote, "headers": {}}, {**remote, "type": "sse"}):
      with self.subTest(mcp_drift=drift):
        settings["mcpServers"]["remote"] = drift
        settings_path.write_text(json.dumps(settings))
        report = run_harness_doctor(home_dir=home, agents_dir=agents, harnesses=("gemini",), which_fn=lambda _: sys.executable)
        self.assertFalse(report["harnesses"]["gemini"]["mcp_parity_ok"])
    sync_harnesses(**opts)
    for spec, expected in (({"httpUrl": "http://example"}, {"httpUrl": "http://example"}),
        ({"type": "sse", "httpUrl": "http://events", "headers": {}}, {"type": "sse", "url": "http://events", "headers": {}}),
        ({"command": "server", "args": ["a"]}, {"command": "server", "args": ["a"]})):
      self.assertEqual(compile_mcp_entry_for_harness("gemini", spec), expected)
      self.assertTrue(_mcp_entry_matches_canonical(expected, spec, harness="gemini"))
    response = MagicMock()
    response.status = 200
    response.read.return_value = json.dumps({"jsonrpc": "2.0", "id": 1,
      "result": {"protocolVersion": "2025-03-26", "capabilities": {}}}).encode()
    with patch("urllib.request.urlopen") as urlopen:
      urlopen.return_value.__enter__.return_value = response
      self.assertTrue(_probe_mcp_server("remote", {"httpUrl": "http://localhost/probe"}, runner=subprocess.run)[0])
      self.assertEqual(urlopen.call_args.args[0].full_url, "http://localhost/probe")
    # Malformed stock settings must abort before any harness writes to disk.
    for invalid in ("{", "[]", '{"mcpServers": []}', '{"hooks": []}',
        *(json.dumps({"hooks": {event: {}}}) for event in ("BeforeTool", "AfterAgent", "Notification", "SessionEnd"))):
      with self.subTest(invalid_settings=invalid):
        settings_path.write_text(invalid)
        snapshot = {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()}
        with self.assertRaises(ValueError):
          sync_harnesses(home_dir=home, agents_dir=agents)
        self.assertEqual(snapshot, {p.relative_to(home): p.read_bytes() for p in home.rglob("*") if p.is_file()})
    settings_path.write_bytes(files_before[Path(".gemini/settings.json")])
    guard_paths = dict(canonical_gd=gd, canonical_ob=agents / "hooks/ocx_hook_bridge.py", canonical_gh=gh)
    self.assertEqual(_prune_stale_managed_hooks([{"hooks": [{"command": "python3 /old/ocx_gemini_hook.py"}]}], **guard_paths), [])
    for flag, target in (("--guardrail", gd), ("--ocx", ocx)):
      prefix = f"{shlex.quote(sys.executable)} {shlex.quote(str(gh))} {flag}"
      self.assertTrue(_command_target_exists(f"{prefix} {shlex.quote(str(target))}", which_fn=lambda _: None))
      self.assertFalse(_command_target_exists(f"{prefix} /missing/target", which_fn=lambda _: None))
      self.assertFalse(_command_target_exists(prefix, which_fn=lambda _: None))
    self.assertTrue(_command_target_exists(f"{shlex.quote(sys.executable)} {shlex.quote(str(gh))} --ocx local-cli",
      which_fn=lambda name: sys.executable if name == "local-cli" else None))
    # Execute the bridge itself: aliases, deny normalization, and fail-closed errors.
    bridge_env = {k: v for k, v in os.environ.items() if not k.startswith(("HERDR_", "OCX_"))}
    def bridge(argv, payload, env=None):
      return subprocess.run([sys.executable, str(gh), *argv], input=json.dumps(payload),
        capture_output=True, text=True, env=env or bridge_env, timeout=5)
    for tool, keys in (("run_shell_command", ("command", "CommandLine", "cmd")),
        ("write_file", ("file_path", "path", "TargetFile", "FilePath", "AbsolutePath")),
        ("replace", ("file_path", "path", "TargetFile", "FilePath", "AbsolutePath"))):
      for key in keys:
        result = bridge(["--guardrail", str(gd)], {"hook_event_name": "BeforeTool", "cwd": str(home),
          "tool_name": tool, "tool_input": {key: "echo ok" if tool == "run_shell_command" else str(home / "ok.txt")}})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["decision"], "allow")
    for body, code, decision in (("sys.exit(7)", 2, "deny"), ("sys.exit(2)", 0, "deny"),
        ("print('invalid')", 2, "deny"), ("print('[]')", 2, "deny"), ("pass", 2, "deny"),
        ("print(json.dumps({'decision': 'block', 'reason': 'blocked'}))", 0, "deny")):
      stub = root / "guardrail_dispatch.py"
      stub.write_text("import json, sys\nprint('failure detail', file=sys.stderr)\n" + body + "\n")
      result = bridge(["--guardrail", str(stub)], {})
      self.assertEqual(result.returncode, code, result.stderr)
      if body == "sys.exit(7)":
        self.assertIn("failure detail", result.stderr)
      if decision:
        self.assertEqual(json.loads(result.stdout)["decision"], decision)
    for bad_stdout in ("", "not-json", "[]"):
      def runner(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=bad_stdout if json.loads(kwargs["input"])["allow"] else '{"decision":"deny"}')
      self.assertFalse(_probe_hook_commands("gemini", ["fake"], {"allow": True}, {"allow": False}, runner=runner)[0])
    capture = root / "event.json"
    event_env = {**bridge_env, "OCX_ROLE": "EXECUTOR", "BRIDGE_CAPTURE": str(capture)}
    for event, original in (("Stop", "AfterAgent"), ("Notification", "Notification"), ("SessionEnd", "SessionEnd")):
      result = bridge(["--event", event, "--ocx", str(ocx)],
        {"hook_event_name": original, "notification_type": "tOoLpErMiSsIoN", "extra": "preserved"}, event_env)
      self.assertEqual((result.returncode, result.stdout.strip()), (0, "{}"))
      self.assertEqual(json.loads(capture.read_text()), {"hook_event_name": event,
        "notification_type": "permission_prompt", "extra": "preserved"})
    capture.unlink()
    result = bridge(["--event", "Stop", "--ocx", str(ocx)], {}, {**event_env, "OCX_ROLE": "planner"})
    self.assertFalse(capture.exists())
    self.assertEqual(result.returncode, 0)
    self.assertEqual(bridge(["--event", "Stop", "--ocx", "/missing/ocx"], {}, event_env).returncode, 0)
    # A short Unix-socket notification is best effort and does not require OCX executor mode.
    sock_path = root / "herdr.sock"
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
      server.bind(str(sock_path))
      server.listen(1)
      server.settimeout(2)
      result = bridge(["--event", "Stop"], {}, {**bridge_env, "HERDR_ENV": "1",
        "HERDR_SOCKET_PATH": str(sock_path), "HERDR_PANE_ID": "w1:p1"})
      conn, _ = server.accept()
      with conn:
        request = json.loads(conn.recv(4096))
      self.assertEqual(request["method"], "pane.report_agent_session")
      self.assertEqual(request["params"]["pane_id"], "w1:p1")
      self.assertEqual(request["params"]["source"], "ocx-gemini-hook")
      self.assertEqual(request["params"]["agent"], "gemini")
      self.assertEqual(result.returncode, 0)
    for raw, flag, expected in (("invalid", "--event", 0), ("[]", "--event", 0),
        ("invalid", "--guardrail", 2), ("[]", "--guardrail", 2)):
      result = subprocess.run([sys.executable, str(gh), flag, "Stop" if flag == "--event" else str(gd),
        "--ocx", str(ocx)], input=raw, capture_output=True, text=True, env=event_env, timeout=5)
      self.assertEqual(result.returncode, expected)
      if flag == "--event":
        self.assertEqual(json.loads(capture.read_text()), {"hook_event_name": "Stop"})
    self.assertEqual(bridge(["--event", "Stop"], {}, {**bridge_env, "HERDR_ENV": "1",
      "HERDR_SOCKET_PATH": str(root / "missing.sock"), "HERDR_PANE_ID": "w1:p1"}).returncode, 0)

    # Unreported thinking is output-priced; raw summary counts survive transcript arrivals.
    model = "gemini-2.5-pro"
    counts = (100, 0, 0, 100020, 0, 100120)
    columns = "input_tokens, cache_create_tokens, cache_read_tokens, output_tokens, reasoning_tokens, total_tokens"
    for shape in ("summary", "message", "session"):
      with self.subTest(usage_shape=shape):
        case = root / shape
        logs = case / "logs"
        logs.mkdir(parents=True)
        cwd = str(case / "demo/.claude/worktrees/price")
        usage = {"input_tokens": 100, "output_tokens": 20, "total_tokens": 100120}
        if shape == "session":
          (logs / "session-price.json").write_text(json.dumps({"sessionId": "price", "cwd": cwd,
            "model": model, "messages": [{"id": "one", "tokens": usage}]}))
        else:
          row = {"type": "result", "session_id": "price", "cwd": cwd, "model": model, "stats": usage}
          if shape == "message":
            row["message_id"] = "one"
          (logs / "stream.jsonl").write_text(json.dumps(row) + "\n")
        opts_usage = dict(claude_projects_dir=case / "absent", codex_sessions_dirs=[], gemini_dirs=[logs], max_age_days=None)
        with TaskStateMachine(case / "ocx.db") as sm:
          sm.create_task(build_contract(task_id="price", project="demo", repo_root=str(case / "demo"), goal="Price"))
          for _ in range(2):
            self.assertEqual(sync_token_logs(sm.connection, **opts_usage)["parse_errors"], 0)
            self.assertEqual(tuple(sm.connection.execute(f"SELECT {columns} FROM token_turns").fetchone()), counts)
            status = evaluate_task_budget(sm.connection, "demo", "price", spec=BudgetSpec(enabled=True, max_cost_usd=0.25))
            self.assertEqual((status.total_tokens, status.estimated_cost_usd, status.within_budget), (100120, 0.5002, False))
          with self.assertRaises(BudgetExceededError):
            enforce_task_budget(sm, "demo", "price", spec=BudgetSpec(enabled=True, max_cost_usd=0.25),
              claude_projects_dir=case / "absent", codex_sessions_dir=[], gemini_dirs=[logs])
          # Legacy stored rows must receive the same conservative price.
          with sm.connection:
            sm.connection.execute("UPDATE token_turns SET output_tokens=20")
          self.assertEqual(evaluate_task_budget(sm.connection, "demo", "price").estimated_cost_usd, 0.5002)
          if shape == "summary":
            self.assertEqual(tuple(sm.connection.execute(f"SELECT {columns} FROM agy_stream_totals").fetchone()),
              (100, 0, 0, 20, 0, 100120))
            (logs / "session-price.json").write_text(json.dumps({"sessionId": "price", "cwd": cwd, "model": model,
              "messages": [{"id": "one", "tokens": {"input": 100, "cached": 100000, "output": 20, "total": 100120}}]}))
            for _ in range(2):
              sync_token_logs(sm.connection, **opts_usage)
              self.assertEqual(tuple(sm.connection.execute(f"SELECT {columns} FROM token_turns").fetchone()),
                (100, 0, 100000, 20, 0, 100120))
              self.assertEqual(evaluate_task_budget(sm.connection, "demo", "price").estimated_cost_usd, 0.0127)
    for category in (0, 1, 2):
      transcript = [0, 0, 0, 20, 0, 100020]
      transcript[category] = 100000
      self.assertEqual(_agy_stream_residuals({model: (100, 0, 0, 40, 0, 200140)}, {model: transcript})[model],
        (0, 0, 0, 100120, 0, 100120) if category == 0 else (100, 0, 0, 100020, 0, 100120))
    for cached in (False, True):
      case = root / f"partial-{cached}"
      logs = case / "logs"
      logs.mkdir(parents=True)
      cwd = str(case / "demo/.claude/worktrees/partial")
      (logs / "stream.jsonl").write_text(json.dumps({"session_id": "partial", "cwd": cwd, "model": model,
        "stats": {"input_tokens": 200, "output_tokens": 40, "total_tokens": 200240}}) + "\n")
      transcript = {"sessionId": "partial", "cwd": cwd, "model": model, "messages": []}
      opts_usage = dict(claude_projects_dir=case / "absent", codex_sessions_dirs=[], gemini_dirs=[logs], max_age_days=None)
      with TaskStateMachine(case / "ocx.db") as sm:
        for n in (1, 2):
          transcript["messages"].append({"id": str(n), "tokens": {"input": 100, "output": 20,
            "cached": 100000 if cached else 0, "thoughts": 0 if cached else 100000, "total": 100120}})
          (logs / "session-partial.json").write_text(json.dumps(transcript))
          for _ in range(2):
            sync_token_logs(sm.connection, **opts_usage)
            rows = sm.connection.execute(f"SELECT {columns} FROM token_turns WHERE turn_key LIKE 'agy-stream:%'").fetchall()
            self.assertEqual([tuple(row) for row in rows], [counts] if n == 1 else [])
            self.assertEqual(sm.connection.execute("SELECT SUM(total_tokens) FROM token_turns").fetchone()[0], 200240)

    # Origin panes fence delayed normal/crash ends and all other hooks after a restart.
    db, state = root / "panes.db", root / "panes.json"
    hook_env = {"OCX_ROLE": "executor", "OCX_PROJECT": "demo", "OCX_TASK_ID": "worker", "HERDR_PANE_ID": "w1:p1"}
    def fire(payload, env=None):
      return process_hook_stdin(json.dumps(payload), env=env or hook_env, db_path=db, state_path=state)
    with TaskStateMachine(db, state) as sm:
      sm.create_task(build_contract(task_id="worker", project="demo", repo_root=str(root), goal="Fence"))
      sm.transition_task("demo", "worker", "running", source="run", herdr_pane_id="w1:p1", herdr_state="working")
      action = fire({"hook_event_name": "SessionEnd"})
      self.assertEqual((action.origin_pane_id, action.herdr_pane_id), ("w1:p1", None))
      sm.transition_task("demo", "worker", "running", source="run", herdr_pane_id="w1:p2")
      restarted = sm.get_task("demo", "worker")
      snapshot, events = state.read_bytes(), sm.get_events("demo", "worker")
      for payload in ({"hook_event_name": "SessionEnd"}, {"hook_event_name": "SessionEnd", "reason": "crash"},
          {"hook_event_name": "Stop"}, {"hook_event_name": "Notification", "notification_type": "permission_prompt"}):
        fire(payload)
        self.assertEqual(sm.get_task("demo", "worker"), restarted)
        self.assertEqual(sm.get_events("demo", "worker"), events)
        self.assertEqual(state.read_bytes(), snapshot)
      current_env = {**hook_env, "HERDR_PANE_ID": "w1:p2"}
      fire({"hook_event_name": "Notification", "notification_type": "permission_prompt"}, current_env)
      self.assertEqual((sm.get_task("demo", "worker").state, sm.get_task("demo", "worker").herdr_pane_id), ("needs_you", "w1:p2"))
      fire({"hook_event_name": "Stop"}, current_env)
      self.assertEqual(sm.get_task("demo", "worker").state, "ready_to_merge")
    # An evicted headless worker is protected by both active and recent archived owners.
    # Each case gets its own state file: `state_path=None` would write the live profile state.json.
    run_evicted_worker_cases(self, root)

    # Archived closed sessions reset their status and can process new hooks after reopen.
    db, state = root / "reopen.db", root / "reopen.json"
    with TaskStateMachine(db, state) as sm:
      for via_cli in (False, True):
        tid = f"reopen-{via_cli}"
        sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(root), goal="Reopen"))
        sm.transition_task("demo", tid, "running", source="test")
        started_at = sm.get_task("demo", tid).started_at
        sm.transition_task("demo", tid, "archived", source="archive", herdr_state="closed")
        if via_cli:
          code, out, err = self._run_cli(["reopen", tid, "--project", "demo", "--to", "running", "--reason", "Retry",
            "--db", str(db), "--state-out", str(state), "--json"])
          self.assertEqual(code, 0, (out, err))
        else:
          sm.reopen_task("demo", tid, to_state="running")
        reopened = sm.get_task("demo", tid)
        self.assertEqual((reopened.state, reopened.herdr_state, reopened.started_at), ("running", "working", started_at))
        env = {**hook_env, "OCX_TASK_ID": tid, "HERDR_PANE_ID": f"w1:p{3 + int(via_cli)}"}
        fire({"hook_event_name": "Notification", "notification_type": "permission_prompt"}, env)
        self.assertEqual(sm.get_task("demo", tid).state, "needs_you")
        fire({"hook_event_name": "Stop"}, env)
        self.assertEqual(sm.get_task("demo", tid).state, "ready_to_merge")
      for target in ("running", "queued", "needs_you", "ready_to_merge"):
        for pane in (None, "w1:p4"):
          tid = f"reset-{target}-{bool(pane)}"
          sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(root), goal="Reset"))
          sm.transition_task("demo", tid, "archived", source="archive", herdr_state="closed")
          task = sm.reopen_task("demo", tid, to_state=target, herdr_pane_id=pane, now_iso="2026-12-03T12:00:00Z")
          expected = {"running": "working", "queued": None, "needs_you": "waiting" if pane else None,
            "ready_to_merge": "done" if pane else "closed"}[target]
          self.assertEqual(task.herdr_state, expected)
          self.assertEqual(task.started_at, "2026-12-03T12:00:00Z" if target == "running" else None)
          sm.transition_task("demo", tid, "archived", source="archive", herdr_state="closed")
          self.assertEqual(sm.reopen_task("demo", tid, to_state=target, herdr_state="explicit").herdr_state, "explicit")
      for pane in (None, "w1:p5"):
        tid = f"closed-{bool(pane)}"
        sm.create_task(build_contract(task_id=tid, project="demo", repo_root=str(root), goal="Reset"))
        sm.transition_task("demo", tid, "running", source="run")
        sm.transition_task("demo", tid, "ready_to_merge", source="test", herdr_state="closed")
        task = sm.transition_task("demo", tid, "needs_you", source="manual", herdr_pane_id=pane)
        self.assertEqual(task.herdr_state, "waiting" if pane else None)
      # Older databases may already contain running+closed; valid hooks must still work.
      with sm.connection:
        sm.connection.execute("UPDATE tasks SET state='running', herdr_state='closed', herdr_pane_id=NULL WHERE task_id='reopen-False'")
      env = {**hook_env, "OCX_TASK_ID": "reopen-False", "HERDR_PANE_ID": "w1:p6"}
      fire({"hook_event_name": "Notification", "notification_type": "permission_prompt"}, env)
      self.assertEqual(sm.get_task("demo", "reopen-False").state, "needs_you")
      # Custom transition callbacks retain their existing keyword contract.
      calls = []
      def transition(project, task_id, to_state, *, source, reason, herdr_pane_id, herdr_state):
        calls.append(to_state)
      action = process_hook_stdin('{"hook_event_name":"SessionEnd"}', env=hook_env, transition_fn=transition)
      self.assertEqual(calls, ["ready_to_merge"])
      self.assertEqual(action.origin_pane_id, "w1:p1")
      self.assertIsNone(classify_claude_hook({"hook_event_name": "Stop"}, {"OCX_ROLE": "planner"}))

  def test_r4_round21_astra_blockers(self) -> None:
    import shlex, sys, tomllib
    from ocx.adapters import GeminiAdapter
    from ocx.autofix import AutoFixResult
    from ocx.containers import CONTAINER_RUNTIME_HOME_REL, translate_container_argv
    from ocx.doctor import _mcp_entry_matches_canonical, _probe_hook_commands
    from ocx.harness_sync import compile_mcp_entry_for_harness, _canonical_to_codex_mcp_dict
    from ocx.harnesses import select_opposite_family_critic
    from ocx.router import _lane

    root = Path(self.enterContext(tempfile.TemporaryDirectory()))
    home, agents = root / "home", root / "agents"
    (agents / "hooks").mkdir(parents=True)
    (agents / "AGENTS.md").write_text("# Shared contract\n")
    guardrail = agents / "hooks/guardrail_dispatch.py"
    guardrail.write_text(_realistic_guard_script())
    canonical = {"httpUrl": "https://example.invalid/mcp", "bearer_token_env_var": "REMOTE_TOK"}
    (agents / "mcp.json").write_text(json.dumps({"mcpServers": {"remote": canonical}}))
    harnesses = ("claude", "codex", "agy", "gemini")
    sync_harnesses(home_dir=home, agents_dir=agents, harnesses=harnesses,
      mcp_servers={"remote": canonical}, python_bin=sys.executable)
    codex = tomllib.loads((home / ".codex/config.toml").read_text())["mcp_servers"]["remote"]
    self.assertEqual(codex, {"url": canonical["httpUrl"], "bearer_token_env_var": "REMOTE_TOK"})
    paths = {"claude": ".claude.json", "agy": ".gemini/config/mcp_config.json", "gemini": ".gemini/settings.json"}
    for harness, path in paths.items():
      actual = json.loads((home / path).read_text())["mcpServers"]["remote"]
      key = "httpUrl" if harness == "gemini" else "url"
      expected = {key: canonical["httpUrl"], "headers": {"Authorization": "Bearer ${REMOTE_TOK}"}}
      if harness != "gemini":
        expected["type"] = "http"
      self.assertEqual(actual, expected)
    which = lambda exe: None if exe == "herdr" else sys.executable
    report = run_harness_doctor(home_dir=home, agents_dir=agents, harnesses=harnesses, which_fn=which)
    self.assertTrue(report["healthy"], report)
    self.assertEqual(report["passed_checks"], report["total_checks"])
    for extra in ({}, {"headers": {"X-Static": "value"}}, {"env_http_headers": {"X-Env": "HEADER_ENV"}},
        {"headers": {"X-Static": "value"}, "env_http_headers": {"X-Env": "HEADER_ENV"}}):
      spec = {**canonical, **extra}
      for harness in harnesses:
        expected = _canonical_to_codex_mcp_dict(spec) if harness == "codex" else compile_mcp_entry_for_harness(harness, spec)
        self.assertTrue(_mcp_entry_matches_canonical(expected, spec, harness=harness))
        wrong = dict(expected)
        key, other = ("httpUrl", "url") if harness == "gemini" else ("url", "httpUrl")
        wrong[other] = wrong.pop(key)
        self.assertFalse(_mcp_entry_matches_canonical(wrong, spec, harness=harness))
    sse = {"type": "sse", "httpUrl": canonical["httpUrl"]}
    for harness in harnesses:
      expected = {"url": canonical["httpUrl"]} if harness == "codex" else compile_mcp_entry_for_harness(harness, sse)
      self.assertTrue(_mcp_entry_matches_canonical(expected, sse, harness=harness))

    hook = home / ".gemini/hooks/ocx_gemini_hook.py"
    payload = {"tool_name": "run_shell_command", "tool_input": {"command": "echo ok"}}
    def assert_denied(proc):
      self.assertEqual(proc.returncode, 2, proc)
      denial = json.loads(proc.stdout)
      self.assertEqual(denial["decision"], "deny")
      self.assertTrue(denial["reason"])
      self.assertTrue(proc.stderr.strip())
    for body in ("sys.exit(1)", "print('crash detail', file=sys.stderr); sys.exit(7)",
        "print('not-json')", "print('[]')", "pass", "import time; time.sleep(30)"):
      with self.subTest(guardrail=body):
        guardrail.write_text("import sys\n" + body + "\n")
        proc = subprocess.run([sys.executable, str(hook), "--guardrail", str(guardrail)],
          input=json.dumps(payload), capture_output=True, text=True, timeout=15)
        assert_denied(proc)
        if "crash detail" in body:
          self.assertEqual(json.loads(proc.stdout)["reason"], "crash detail")
        if body == "sys.exit(1)":
          self.assertIn("1", json.loads(proc.stdout)["reason"])
    for raw in ("not-json", "[]", *(json.dumps({"tool_input": value}) for value in ([], "bad", None, False, 0))):
      assert_denied(subprocess.run([sys.executable, str(hook), "--guardrail", str(guardrail)],
        input=raw, capture_output=True, text=True, timeout=5))
    assert_denied(subprocess.run([sys.executable, str(hook), "--guardrail", str(root / "missing.py")],
      input=json.dumps(payload), capture_output=True, text=True, timeout=5))
    # Exercise exceptions from subprocess.run itself without changing the generated bridge.
    namespace = {"__name__": "bridge_test"}
    exec(compile(hook.read_text(), str(hook), "exec"), namespace)
    for error in (OSError("unavailable"), subprocess.SubprocessError("failed"), subprocess.TimeoutExpired("guardrail", 10)):
      out, err = io.StringIO(), io.StringIO()
      with patch.object(sys, "argv", [str(hook), "--guardrail", str(guardrail)]), patch.object(
          sys, "stdin", io.StringIO(json.dumps(payload))), patch("subprocess.run", side_effect=error), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = namespace["main"]()
      assert_denied(subprocess.CompletedProcess([], code, out.getvalue(), err.getvalue()))
    guardrail.write_text("import sys\nsys.exit(1)\n")
    command = shlex.join([sys.executable, str(hook), "--guardrail", str(guardrail)])
    self.assertEqual(_probe_hook_commands("gemini", [command], payload, payload, runner=subprocess.run), (False, False))
    broken = run_harness_doctor(home_dir=home, agents_dir=agents, harnesses=("gemini",), which_fn=which)
    self.assertFalse(broken["healthy"])
    self.assertFalse(broken["harnesses"]["gemini"]["guardrail_probe_ok"])
    for body, decision in (("print('{}')", "allow"),
        ("print('{\"decision\": \"block\"}')", "deny"), ("sys.exit(2)", "deny")):
      guardrail.write_text("import sys\n" + body + "\n")
      normal = subprocess.run([sys.executable, str(hook), "--guardrail", str(guardrail)],
        input=json.dumps(payload), capture_output=True, text=True, timeout=5)
      self.assertEqual(normal.returncode, 0, normal.stderr)
      self.assertEqual(json.loads(normal.stdout)["decision"], decision)

    wt = root / "worktree"
    wt.mkdir()
    for alias in ("gemini", "gemini-cli"):
      adapter = get_adapter(alias)
      self.assertIsInstance(adapter, GeminiAdapter)
      self.assertEqual(adapter.kind, "gemini")
      self.assertEqual(_lane(alias), "gemini")
      contract = build_contract(task_id="stock", project="demo", repo_root=str(wt), executor=alias, goal="Fix")
      self.assertEqual(contract.executor, "gemini")
      for restricted in (False, True):
        approval = ["--approval-mode", "auto_edit" if restricted else "yolo"]
        plan = adapter.build_launch_plan(contract, prompt_text="--fix this", restricted=restricted)
        expected_prompt = attach_sandbox_browser_note("--fix this", restricted=True) if restricted else "--fix this"
        self.assertEqual(plan.argv, ("gemini", "--model", "gemini-2.5-pro",
          *(["--sandbox"] if restricted else []), *approval, f"--prompt-interactive={expected_prompt}"))
        self.assertEqual(plan.herdr_kind, "gemini")
        self.assertEqual(plan.herdr_args, plan.argv[1:])
        self.assertEqual(plan.herdr_args[slice(*plan.herdr_prompt_slot)], (f"--prompt-interactive={expected_prompt}",))
        self.assertIsNone(adapter.build_launch_plan(contract, prompt_text="").herdr_prompt_slot)
        boxed = translate_container_argv(plan)
        self.assertEqual(boxed, ("gemini", *approval, "--model", "gemini-2.5-pro", f"--prompt={expected_prompt}"))
        for prompt in (["--prompt-interactive=--fix this"], ["-i", "--fix this"],
            ["--prompt-interactive", "--fix this"], ["--fix this"], ["--", "--fix this"]):
          for in_container in (False, True):
            raw = ["gemini", "--model", "gemini-2.5-pro", "--sandbox", "--mode", "auto", "--effort=high",
              "--effort", "high", "--mode=plan", "--dangerously-skip-permissions", "--approval-mode=yolo", *prompt]
            argv = build_unattended_harness_argv("gemini", raw, workdir=str(wt), restricted=restricted, in_container=in_container)
            self.assertEqual(argv, ["gemini", *(["--sandbox"] if restricted and not in_container else []),
              *approval, "--model", "gemini-2.5-pro", "--prompt=--fix this"])
    base = ["gemini", "--output-format", "json", "--approval-mode", "plan", "--model", "gemini-2.5-pro"]
    for stdin in (False, True):
      self.assertEqual(build_critic_command("gemini", "gemini-2.5-pro", wt, "--review", use_stdin=stdin),
        base if stdin else [*base, "--prompt=--review"])
    self.assertEqual(select_opposite_family_critic("claude", available_fn=lambda exe: exe == "gemini"), "gemini")
    self.assertEqual(select_opposite_family_critic("gemini"), "codex")
    for alias in ("agy", "antigravity", "hydrogen"):
      self.assertIsInstance(get_adapter(alias), AgyAdapter)
      self.assertEqual(_lane(alias), "agy")

    db, state, config = root / "tasks.db", root / "state.json", root / "config.json"
    save_config(OcxConfig(), config)
    with TaskStateMachine(db, state) as sm:
      sm.create_task(build_contract(task_id="repair", project="demo", repo_root=str(wt), worktree=str(wt), executor="gemini", goal="Fix"))
    def dispatch_once(machine, task, *, repair_dispatcher, **kwargs):
      self.assertEqual(repair_dispatcher(task, "--fix", 1), 0)
      return AutoFixResult(task.project, task.task_id, True, 1, "ready_to_merge", None, "Repaired")
    for restricted in (False, True):
      with patch("ocx.cli.run_autofix_loop", side_effect=dispatch_once), patch("ocx.cli.run_guarded_host_repair", return_value=0) as repair:
        code, output, err = self._run_cli(["--db", str(db), "--state-out", str(state), "autofix", "repair",
          "--config-path", str(config), "--json", *(["--restricted"] if restricted else [])])
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(output)["passed"])
        expected_prompt = attach_sandbox_browser_note("--fix", restricted=True) if restricted else "--fix"
        self.assertEqual(repair.call_args.args[0], ["gemini", *(["--sandbox"] if restricted else []),
          "--approval-mode", "auto_edit" if restricted else "yolo", "--model", "gemini-2.5-pro", f"--prompt={expected_prompt}"])

    for restricted in (False, True):
      plan = get_adapter("gemini").build_launch_plan(contract, prompt_text="Fix", restricted=restricted, db_path=db)
      for key in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        backend = ContainerBackend(ContainerSpec(image="worker:local"), auth_env={key: "test-key"})
        env_file = backend._prepare_harness_runtime_env_file(plan)
        self.addCleanup(env_file.unlink, missing_ok=True)
        self.assertEqual("GOOGLE_GENAI_USE_VERTEXAI=true" in env_file.read_text(), key == "GOOGLE_API_KEY")
      policy = wt / CONTAINER_RUNTIME_HOME_REL / ".gemini/policies/ocx-restricted.toml"
      def docker(cmd, **kwargs):
        if "--entrypoint" not in cmd:
          self.assertEqual(policy.is_file(), restricted)
          if restricted:
            self.assertEqual(tomllib.loads(policy.read_text())["rule"][0]["toolName"], "run_shell_command")
          # Stock Gemini logs use the same ingestion surface as Antigravity logs.
          logs = wt / CONTAINER_RUNTIME_HOME_REL / ".gemini/tmp"
          logs.mkdir(parents=True, exist_ok=True)
          (logs / "session-stock.json").write_text(json.dumps({"sessionId": "stock-session", "startTime": "2026-12-04T12:00:00Z",
            "cwd": str(wt), "messages": [{"id": "turn", "model": "gemini-2.5-pro", "tokens": {"input": 100, "output": 20}}]}))
        return subprocess.CompletedProcess(cmd, 0, "", "")
      backend = ContainerBackend(ContainerSpec(image="worker:local"), auth_env={"GEMINI_API_KEY": "test-key"}, runner=docker)
      self.assertEqual(backend.launch(plan, task_id="repair", wait=True).exit_code, 0)
      self.assertFalse((wt / CONTAINER_RUNTIME_HOME_REL).exists())
    with TaskStateMachine(db, state) as sm:
      self.assertGreater(sm.connection.execute("SELECT COUNT(*) FROM token_turns").fetchone()[0], 0)

  def _instruction_home(self, *, staff: bool = True) -> tuple[Path, Path]:
    home = Path(self.enterContext(tempfile.TemporaryDirectory()))
    agents = home / ".agents"
    agents.mkdir()
    (agents / "AGENTS.md").write_text("# Shared contract\n")
    friction = home / ".claude/context/friction-rules.md"
    friction.parent.mkdir(parents=True)
    friction.write_text("Friction rules\n")
    if staff:
      (home / ".claude/team-staff.md").write_text("Team staff rules\n")
    return home, agents

  @staticmethod
  def _instruction_change(result: dict, harness: str) -> dict:
    return next(c for c in result["changes"] if c["harness"] == harness and c["kind"] == "instructions")

  def test_harness_sync_claude_tilde_imports_are_ok_and_staff_not_injected(self) -> None:
    home, agents = self._instruction_home()
    claude_md = home / ".claude/CLAUDE.md"
    original = "# Global\n@~/.agents/AGENTS.md\n@~/.claude/context/friction-rules.md\n\nMine\n"
    claude_md.write_text(original)
    result = sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("claude",), dry_run=True)
    self.assertFalse(self._instruction_change(result, "claude")["changed"])
    result = sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("claude",))
    self.assertFalse(self._instruction_change(result, "claude")["changed"])
    self.assertEqual(claude_md.read_text(), original)
    self.assertNotIn("team-staff.md", claude_md.read_text())

  def test_harness_sync_bootstrap_never_injects_staff_files(self) -> None:
    home, agents = self._instruction_home()
    for harnesses, path in ((("claude",), home / ".claude/CLAUDE.md"),
                            (("agy",), home / ".gemini/config/GEMINI.md"),
                            (("gemini",), home / ".gemini/GEMINI.md")):
      sync_harnesses(home_dir=home, agents_dir=agents, harnesses=harnesses)
      text = path.read_text()
      self.assertNotIn("staff", text, path)
      self.assertIn(str(agents / "AGENTS.md"), text, path)
      self.assertIn(str(home / ".claude/context/friction-rules.md"), text, path)

  def test_harness_sync_tilde_imports_recognized_for_gemini_and_agy(self) -> None:
    home, agents = self._instruction_home()
    gemini_md = home / ".gemini/GEMINI.md"
    gemini_md.parent.mkdir()
    gemini_text = "@~/.agents/AGENTS.md\n@~/.claude/context/friction-rules.md\n\nMine\n"
    gemini_md.write_text(gemini_text)
    agy_md = home / ".gemini/config/GEMINI.md"
    agy_md.parent.mkdir()
    agy_text = ("# Global\n@[Global Agent Contract](~/.agents/AGENTS.md)\n"
                "@[Friction Rules](~/.claude/context/friction-rules.md)\n")
    agy_md.write_text(agy_text)
    result = sync_harnesses(home_dir=home, agents_dir=agents, harnesses=("gemini", "agy"))
    self.assertFalse(self._instruction_change(result, "gemini")["changed"])
    self.assertFalse(self._instruction_change(result, "agy")["changed"])
    self.assertEqual(gemini_md.read_text(), gemini_text)
    self.assertEqual(agy_md.read_text(), agy_text)

if __name__ == "__main__":
  unittest.main()
