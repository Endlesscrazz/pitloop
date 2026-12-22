"""Profile isolation, freshness and attribution of token telemetry, end to end.

Every test is hermetic: a temporary HOME, a temporary profile registry, explicit log roots and an
injected clock. Nothing reads the real ~/.claude, ~/.codex, ~/.gemini or a live profile database.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from pitloop import cli, config, tokens
from pitloop.budgets import BudgetExceededError, enforce_task_budget, evaluate_task_budget, sync_budget_tokens
from pitloop.containers import CONTAINER_RUNTIME_HOME_REL, _record_container_usage, ingest_container_runtime_usage
from pitloop.evals import evaluate_harness_suite
from pitloop.insights import build_insights_report, render_insights_text
from pitloop.otel import build_task_spans
from pitloop.router import suggest_route
from pitloop.routing_calibration import calibrate_routing
from pitloop.schema import SQLITE_DDL, BudgetSpec
from pitloop.state_machine import TaskStateMachine
from pitloop.tokens import (
    _build_gemini_project_hash_map, get_task_attribution_status, get_telemetry_freshness,
    get_today_telemetry, get_token_report, sync_token_logs,
)
from pitloop.workspace_profiles import (
    activate_workspace_profile, load_workspace_profiles, resolve_path_profile_ownership,
    resolve_telemetry_scope,
)

NOW = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
STORED_TABLES = (
    "token_turns", "tool_telemetry", "token_file_contexts", "codex_session_totals",
    "agy_stream_totals", "token_watermarks",
)


def iso(moment: datetime) -> str:
    return moment.isoformat().replace("+00:00", "Z")


def claude_turn(cwd, *, session="claude-s", message="m1", tokens=100, ts=None, tool=None):
    content = [{"type": "tool_use", "id": tool, "name": "Bash", "input": {}}] if tool else []
    return {
        "type": "assistant", "sessionId": session, "cwd": cwd, "timestamp": ts or iso(NOW - timedelta(hours=1)),
        "message": {"id": message, "model": "claude-opus", "content": content,
                    "usage": {"input_tokens": tokens, "output_tokens": 0}},
    }


def codex_meta(session, cwd):
    return {"type": "session_meta", "payload": {"id": session, "cwd": cwd, "model": "gpt-6"}}


def codex_context(cwd):
    return {"type": "turn_context", "payload": {"cwd": cwd, "model": "gpt-6"}}


def codex_total(total, *, last=None, ts=None):
    info = {"total_token_usage": {"input_tokens": total, "output_tokens": 0, "total_tokens": total}}
    if last is not None:
        info["last_token_usage"] = {"input_tokens": last, "output_tokens": 0, "total_tokens": last}
    return {"type": "event_msg", "timestamp": ts or iso(NOW - timedelta(hours=1)),
            "payload": {"type": "token_count", "info": info}}


def codex_tool(call_id):
    return {"type": "response_item", "timestamp": iso(NOW - timedelta(hours=1)),
            "payload": {"type": "function_call", "name": "shell", "call_id": call_id}}


def agy_summary(session, total, *, cwd=None, model="gemini-pro"):
    row = {"session_id": session, "model": model, "timestamp": iso(NOW - timedelta(hours=1)),
           "usage": {"input_tokens": total, "output_tokens": 0, "total_tokens": total}}
    return {**row, "cwd": cwd} if cwd else row


def agy_models(session, readings, *, cwd=None):
    """A cumulative summary with one (input, output) reading for each model."""
    row = {"session_id": session, "timestamp": iso(NOW - timedelta(hours=1)), "stats": {"models": {
        model: {"tokens": {"input_tokens": used, "output_tokens": out, "total_tokens": used + out}}
        for model, (used, out) in readings.items()}}}
    return {**row, "cwd": cwd} if cwd else row


def _varint(value):
    out = bytearray()
    while True:
        value, low = value >> 7, value & 0x7F
        out.append(low | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _proto(number, value):
    if isinstance(value, int):
        return _varint(number << 3) + _varint(value)
    return _varint(number << 3 | 2) + _varint(len(value)) + value


def write_agy_db(path, session, cwd, tokens=100):
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("CREATE TABLE trajectory_metadata_blob (data BLOB)")
        conn.execute("CREATE TABLE steps (idx INTEGER, step_type INTEGER, metadata BLOB)")
        blob = _proto(6, session.encode()) + (_proto(7, f"file://{cwd}".encode()) if cwd else b"")
        conn.execute("INSERT INTO trajectory_metadata_blob VALUES (?)", (blob,))
        conn.execute("INSERT INTO steps VALUES (1, 15, ?)", (_proto(9, _proto(2, tokens) + _proto(3, 5)),))
    return path


def write_rows(path, rows, *, append=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a" if append else "w", encoding="utf-8") as stream:
        stream.writelines(json.dumps(row) + "\n" for row in rows)
    return path


class ProfileCase(unittest.TestCase):
    """Three profiles (a, b, c), each with one root and one database, that share the same log roots."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="pitloop-b1-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.home = self.root / "home"
        self.registry = self.home / ".config" / "pitloop" / "profiles.toml"
        self.registry.parent.mkdir(parents=True)
        self.claude, self.codex, self.gemini = (self.root / "logs" / name for name in ("claude", "codex", "gemini"))
        for path in (self.claude, self.codex, self.gemini):
            path.mkdir(parents=True)
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        for key in config.SETTINGS:
            os.environ.pop(f"PITLOOP_{key}", None)
            os.environ.pop(f"OCX_{key}", None)
        os.environ.pop("PITLOOP_PROFILE", None)
        os.environ.update(HOME=str(self.home), PITLOOP_PROFILES_PATH=str(self.registry))
        self.dirs = {name: self.root / name for name in "abc"}
        for path in self.dirs.values():
            path.mkdir()
        self.write_registry({name: [path] for name, path in self.dirs.items()})

    def write_registry(self, matches, *, databases=None):
        lines = []
        for name, roots in matches.items():
            database = (databases or {}).get(name, self.root / "db" / f"{name}.db")
            lines += [f"[profiles.{name}]", f"match_paths = {json.dumps([str(root) for root in roots])}",
                      f'db_path = "{database}"']
        self.registry.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.profiles = load_workspace_profiles(self.registry)[1]

    def cwd(self, profile, project="app", task=None):
        path = self.dirs[profile] / "projects" / project
        return str(path / ".claude" / "worktrees" / task if task else path)

    def open_db(self, profile):
        path = self.root / "db" / f"{profile}.db"
        path.parent.mkdir(exist_ok=True)
        connection = sqlite3.connect(path)
        self.addCleanup(connection.close)
        connection.executescript(SQLITE_DDL)
        return connection

    def sync(self, connection, *, now=NOW, **options):
        options = {"claude_projects_dir": self.claude, "codex_sessions_dirs": [self.codex],
                   "gemini_dirs": [self.gemini], **options}
        return sync_token_logs(connection, now=now, **options)

    def sync_fresh(self, profile, **options):
        """Sync through a new connection, as a new process would."""
        connection = self.open_db(profile)
        self.sync(connection, **options)
        return connection

    def total(self, connection, where="1 = 1"):
        return connection.execute(f"SELECT COALESCE(SUM(total_tokens), 0) FROM token_turns WHERE {where}").fetchone()[0]

    def dump(self, connection):
        existing = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        return {table: [list(row) for row in connection.execute(f"SELECT * FROM {table}")] if table in existing else []
                for table in STORED_TABLES}

    def assert_empty(self, connection):
        self.assertEqual({table: rows for table, rows in self.dump(connection).items() if rows}, {})

    def assert_no_trace(self, payload, *needles):
        text = payload if isinstance(payload, str) else json.dumps(payload)
        for needle in needles:
            self.assertNotIn(str(needle), text)

    def add_turn(self, connection, key, cwd, *, project="app", task="t1", tokens=100, ts=None,
                 harness="claude", session=None, superseded=0):
        connection.execute(
            "INSERT INTO token_turns (turn_key, superseded, harness, session_id, ts, cwd, project, task_id, role, "
            "model, input_tokens, total_tokens) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'executor', 'claude-opus', ?, ?)",
            (key, superseded, harness, session or key, ts or iso(NOW - timedelta(hours=1)), cwd, project, task,
             tokens, tokens),
        )
        connection.commit()

    def add_tool(self, connection, key, session, *, project="app"):
        connection.execute(
            "INSERT INTO tool_telemetry (tool_key, harness, session_id, ts, project, task_id, tool_name, tool_class) "
            "VALUES (?, 'claude', ?, ?, ?, 't1', 'Bash', 'shell_test')",
            (key, session, iso(NOW - timedelta(hours=1)), project),
        )
        connection.commit()

    def add_task(self, connection, *, project="app", task="t1", worktree=None, repo_root=None,
                 updated=None, state="running", attempt=1, started=None):
        updated = updated if updated is not None else iso(NOW - timedelta(minutes=30))
        connection.execute(
            "INSERT INTO tasks (project, task_id, repo_root, branch, base_ref, goal, worktree, state, created_at, "
            "updated_at, started_at, attempt_id) VALUES (?, ?, ?, 'x', 'main', 'g', ?, ?, ?, ?, ?, ?)",
            (project, task, repo_root or self.cwd("a", project), worktree or self.cwd("a", project, task), state,
             iso(NOW - timedelta(hours=3)), updated, started or iso(NOW - timedelta(hours=2)), attempt),
        )
        connection.commit()

    def add_cut(self, connection, when, *, project="app", task="t1"):
        connection.execute(
            "INSERT INTO task_events (project, task_id, from_state, to_state, source, created_at) "
            "VALUES (?, ?, NULL, 'queued', 'cut', ?)", (project, task, iso(when)))
        connection.commit()

    def seed_mixed(self, connection):
        """A ledger from before isolation: one foreign, one unmapped, one NULL-cwd and two owned rows."""
        worktree = self.cwd("a", task="t1")
        self.add_turn(connection, "old-foreign", self.cwd("b", task="t1"), tokens=5000, session="foreign-session")
        self.add_turn(connection, "old-unmapped", "/nowhere/projects/app", tokens=700)
        self.add_turn(connection, "old-null", None, tokens=90)
        self.add_turn(connection, "old-owned", worktree, tokens=100, session="owned-session")
        self.add_turn(connection, "new-owned", worktree, tokens=200, session="owned-session")
        self.add_tool(connection, "tool-foreign", "foreign-session")
        self.add_tool(connection, "tool-owned", "owned-session")
        self.add_task(connection)


class CharacterizationTests(ProfileCase):
    def write_session(self, claude_root, profile):
        write_rows(claude_root / f"{profile}.jsonl", [
            claude_turn(self.cwd(profile), session=f"session-{profile}", tool=f"tool-{profile}")])

    def counts(self, connection):
        return tuple(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                     for table in ("token_turns", "tool_telemetry"))

    def test_shared_and_independent_log_roots_give_one_turn_and_one_tool_each(self):
        for shared in (True, False):
            for profile, other in (("a", "b"), ("b", "a")):
                with self.subTest(shared=shared, profile=profile):
                    root = self.root / f"shared-{shared}" / ("all" if shared else profile)
                    for name in ("a", "b") if shared else (profile,):
                        self.write_session(root, name)
                    connection = sqlite3.connect(":memory:")
                    self.addCleanup(connection.close)
                    connection.executescript(SQLITE_DDL)
                    self.sync(connection, claude_projects_dir=root, profile=profile)
                    self.assertEqual(self.counts(connection), (1, 1))
                    report = get_token_report(connection, now=NOW, profile=profile)
                    self.assertEqual(report["totals"]["total_tokens"], 100)
                    for payload in (self.dump(connection), report):
                        self.assert_no_trace(payload, self.dirs[other], f"session-{other}", f"tool-{other}")

    def test_no_registry_keeps_the_single_ledger_behaviour(self):
        self.registry.unlink()
        for profile in ("a", "b"):
            self.write_session(self.claude, profile)
        connection = sqlite3.connect(self.root / "legacy.db")
        self.addCleanup(connection.close)
        connection.executescript(SQLITE_DDL)
        summary = self.sync(connection)
        self.assertEqual(summary, {"files_scanned": 2, "turns_upserted": 2, "parse_errors": 0})
        self.assertEqual(self.counts(connection), (2, 2))
        self.assertEqual(get_token_report(connection, now=NOW)["excluded_foreign_rows"], 0)


class OwnershipTests(ProfileCase):
    def owner(self, path, active="a"):
        return resolve_path_profile_ownership(path, self.profiles.get(active), self.profiles)

    def test_legacy_mode_is_unscoped(self):
        self.assertEqual(resolve_path_profile_ownership("/x", None, {}), ("unscoped", None))

    def test_root_containment_nesting_and_sibling_prefix(self):
        outer = self.root / "tmp" / "a"
        self.write_registry({"a": [outer], "b": [outer / "nested"]})
        self.assertEqual(self.owner(outer), ("owned", "a"))
        self.assertEqual(self.owner(str(outer / "x")), ("owned", "a"))
        self.assertEqual(self.owner(str(outer / "nested" / "x")), ("foreign", "b"))
        self.assertEqual(self.owner(str(outer / "nested" / "x"), "b"), ("owned", "b"))
        self.assertEqual(self.owner(f"{outer}2"), ("unmapped", None))
        self.assertEqual(self.owner(outer / "nested" / "x"), ("foreign", "b"))
        self.assertEqual(self.owner(Path("projects/app")), ("unmapped", None))

    def test_equal_roots_are_ambiguous_but_a_deeper_unique_root_wins(self):
        shared = self.root / "shared"
        self.write_registry({"a": [shared], "b": [f"{shared}/", shared / "only-b"]})
        self.assertEqual(self.owner(str(shared / "x")), ("ambiguous", None))
        self.assertEqual(self.owner(str(shared / "x"), "b"), ("ambiguous", None))
        self.assertEqual(self.owner(str(shared / "only-b")), ("foreign", "b"))

    def test_empty_relative_and_invalid_paths_are_unmapped(self):
        with contextlib.chdir(self.dirs["a"]):
            for value in (None, "", "  ", ".", "projects/app", "hash:abc", "/bad\0path", 7):
                with self.subTest(value=value):
                    self.assertEqual(self.owner(value), ("unmapped", None))

    def test_symlink_resolves_to_its_target_owner(self):
        link = self.dirs["a"] / "link"
        link.symlink_to(self.dirs["b"])
        self.assertEqual(self.owner(str(link)), ("foreign", "b"))

    def git(self, cwd, *arguments):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *arguments],
                       cwd=cwd, check=True, capture_output=True)

    def test_linked_worktrees_must_agree_with_their_main_repository(self):
        for name in ("a", "b"):
            repo = self.dirs[name] / "repo"
            repo.mkdir()
            self.git(repo, "init", "-q")
            self.git(repo, "commit", "-q", "--allow-empty", "-m", "x")
        inside, crossed, outside = self.dirs["a"] / "wt", self.dirs["a"] / "crossed", self.root / "outside-wt"
        self.git(self.dirs["a"] / "repo", "worktree", "add", "-q", str(inside))
        self.git(self.dirs["b"] / "repo", "worktree", "add", "-q", str(crossed))
        self.git(self.dirs["a"] / "repo", "worktree", "add", "-q", str(outside))
        (outside / "sub").mkdir()
        self.assertEqual(self.owner(str(inside)), ("owned", "a"))
        for active in ("a", "b"):
            self.assertEqual(self.owner(str(crossed), active), ("ambiguous", None))
        self.assertEqual(self.owner(str(outside / "sub")), ("owned", "a"))
        self.assertEqual(self.owner(str(outside), "b"), ("foreign", "a"))
        self.assertEqual(self.owner(str(self.root / "missing")), ("unmapped", None))


class ScopeTests(ProfileCase):
    def test_database_binds_its_profile_and_direct_callers_cannot_bypass_it(self):
        self.assertEqual(resolve_telemetry_scope(self.open_db("a")).name, "a")

    def test_scope_classifies_path_objects_like_strings(self):
        scope = resolve_telemetry_scope(self.open_db("a"))
        cases = ((self.dirs["a"] / "x", "owned"), (self.dirs["b"] / "x", "foreign"),
                 (self.root / "elsewhere", "unmapped"), (Path("relative"), "unmapped"))
        for path, expected in cases:
            for value in (path, str(path)):
                with self.subTest(value=value):
                    self.assertEqual((scope.classify(value), scope.owns(value)), (expected, expected == "owned"))

    def test_conflicting_profile_and_database_are_refused_before_any_write(self):
        write_rows(self.claude / "a.jsonl", [claude_turn(self.cwd("a"))])
        connection = self.open_db("b")
        with activate_workspace_profile(self.profiles["a"]), self.assertRaisesRegex(ValueError, "belongs to profile 'b'"):
            self.sync(connection)
        os.environ["PITLOOP_PROFILE"] = "a"
        with self.assertRaisesRegex(ValueError, "belongs to profile 'b'"):
            self.sync(connection)
        self.assert_empty(connection)

    def test_bad_registry_unknown_profile_and_shared_database_are_refused(self):
        connection = self.open_db("a")
        with self.subTest("unknown"), mock.patch.dict(os.environ, PITLOOP_PROFILE="nobody"):
            with self.assertRaisesRegex(ValueError, "Unknown workspace profile"):
                resolve_telemetry_scope(connection)
        shared = self.root / "db" / "a.db"
        self.write_registry({"a": [self.dirs["a"]], "b": [self.dirs["b"]]}, databases={"a": shared, "b": shared})
        for name in (None, "a"):
            with self.subTest("duplicate", profile=name), self.assertRaisesRegex(ValueError, "Duplicate DB path"):
                resolve_telemetry_scope(connection, profile=name)
        self.registry.write_text("[profiles", encoding="utf-8")
        with self.subTest("malformed"), self.assertRaisesRegex(ValueError, "Invalid workspace profile registry"):
            resolve_telemetry_scope(connection)

    def test_unregistered_database_needs_a_named_profile_only_when_a_registry_exists(self):
        connection = sqlite3.connect(self.root / "stray.db")
        self.addCleanup(connection.close)
        connection.executescript(SQLITE_DDL)
        with self.assertRaisesRegex(ValueError, "not registered"):
            self.sync(connection)
        self.assertEqual(resolve_telemetry_scope(connection, profile="a").name, "a")
        with contextlib.closing(sqlite3.connect(":memory:")) as memory:
            self.assertFalse(resolve_telemetry_scope(memory).is_scoped)
        self.registry.unlink()
        self.assertFalse(resolve_telemetry_scope(connection).is_scoped)

    def test_scratch_parse_is_only_for_memory_and_explicit_private_roots(self):
        write_rows(self.claude / "x.jsonl", [claude_turn("/workspace")])
        on_disk = self.open_db("a")
        with self.assertRaisesRegex(ValueError, "in-memory"):
            self.sync(on_disk, _allow_unscoped_scratch=True)
        with contextlib.closing(sqlite3.connect(":memory:")) as memory:
            memory.executescript(SQLITE_DDL)
            for name in ("claude_projects_dir", "codex_sessions_dirs", "gemini_dirs"):
                with self.subTest(name), self.assertRaisesRegex(ValueError, "explicit"):
                    self.sync(memory, _allow_unscoped_scratch=True, **{name: None})
            with self.assertRaisesRegex(ValueError, "home directory"):
                self.sync(memory, _allow_unscoped_scratch=True,
                          claude_projects_dir=self.home / ".claude" / "projects")
            os.environ["PITLOOP_PROFILE"] = "a"
            self.assertEqual(self.sync(memory, _allow_unscoped_scratch=True)["turns_upserted"], 1)

    def test_scratch_parse_refuses_every_path_that_overlaps_a_shared_root(self):
        shared = self.home / ".claude" / "projects"
        write_rows(shared / "sub" / "x.jsonl", [claude_turn("/workspace")])
        link = self.root / "link"
        link.symlink_to(self.home / ".claude")
        paths = (self.root, self.home, self.home / ".claude", shared, shared / "sub", link, self.home / ".codex",
                 self.home / ".codex" / "sessions" / "2026", self.home / ".gemini" / "tmp" / "x",
                 self.home / ".gemini" / "antigravity-cli" / "conversations")
        for path in paths:
            for option in ("claude_projects_dir", "codex_sessions_dirs", "gemini_dirs"):
                with self.subTest(path=path, option=option), contextlib.closing(sqlite3.connect(":memory:")) as memory:
                    memory.executescript(SQLITE_DDL)
                    with self.assertRaisesRegex(ValueError, "home directory"):
                        self.sync(memory, _allow_unscoped_scratch=True,
                                  **{option: path if option == "claude_projects_dir" else [path]})
                    self.assertEqual(self.total(memory), 0)

    def assert_scratch_refused(self, path):
        with contextlib.closing(sqlite3.connect(":memory:")) as memory:
            memory.executescript(SQLITE_DDL)
            with self.assertRaisesRegex(ValueError, "home directory"):
                self.sync(memory, _allow_unscoped_scratch=True, claude_projects_dir=path)

    def test_scratch_parse_refuses_a_relative_path_inside_a_shared_root(self):
        inside = self.home / ".claude" / "projects" / "sub"
        inside.mkdir(parents=True)
        for path in (Path("."), Path("x"), Path("..")):
            with self.subTest(path=path), contextlib.chdir(inside):
                self.assert_scratch_refused(path)

    def test_scratch_parse_refuses_another_spelling_of_a_shared_root(self):
        shared = self.home / ".claude" / "projects"
        with self.subTest("case, before the folder exists"), mock.patch("sys.platform", "darwin"):
            self.assert_scratch_refused(self.home / ".CLAUDE" / "PROJECTS")
            self.assert_scratch_refused(self.home / ".CLAUDE" / "PROJECTS" / "sub")
        shared.mkdir(parents=True)
        same_folder = self.root / "same-folder"  # a second name for one folder, such as a firmlink
        same_folder.mkdir()

        def samefile(one, other, original=os.path.samefile):
            return {Path(one), Path(other)} == {shared, same_folder} or original(one, other)

        with self.subTest("same folder"), mock.patch("os.path.samefile", samefile):
            self.assert_scratch_refused(same_folder)
            self.assert_scratch_refused(same_folder / "sub")


class ContainerTests(ProfileCase):
    TABLES = ("token_turns", "codex_session_totals", "agy_stream_totals")

    def ingest(self, *, call=ingest_container_runtime_usage, database="a", **overrides):
        mount = Path(tempfile.mkdtemp(dir=self.root))
        self.runtime = mount / CONTAINER_RUNTIME_HOME_REL
        write_rows(self.runtime / ".claude/projects/w/x.jsonl", [claude_turn("/workspace")])
        write_rows(self.runtime / ".codex/sessions/x.jsonl", [codex_meta("cx", "/workspace"), codex_total(40)])
        write_rows(self.runtime / ".gemini/tmp/x.jsonl", [agy_summary("ax", 30, cwd="/workspace")])
        target = {"project": "app", "task_id": "t1", "host_worktree": self.cwd("a", task="t1"),
                  "db_path": self.root / "db" / f"{database}.db", **overrides}
        return call(mount, **target)

    def stored(self, database="a"):
        tables = self.dump(self.open_db(database))
        return {name: len(tables[name]) for name in self.TABLES if tables[name]}

    def test_valid_owned_worktree_with_its_task_row_is_ingested(self):
        self.add_task(self.open_db("a"))
        self.assertGreater(self.ingest(), 0)
        self.assertEqual(set(self.stored()), set(self.TABLES))
        self.assertEqual(self.total(self.open_db("a")), 170)
        self.assertFalse(self.runtime.exists())

    def test_missing_task_row_is_refused_with_zero_writes(self):
        self.open_db("a")
        with self.assertRaisesRegex(ValueError, "no such task"):
            self.ingest()
        self.assertEqual(self.stored(), {})
        self.assertFalse(self.runtime.exists())

    def test_missing_ledger_is_refused_and_not_created(self):
        with self.assertRaisesRegex(ValueError, "no such task"):
            self.ingest()
        self.assertFalse((self.root / "db").exists())

    def test_unowned_mismatched_and_conflicting_targets_are_refused_with_zero_writes(self):
        self.add_task(self.open_db("a"))
        self.add_task(self.open_db("a"), task="foreign-row", worktree=self.cwd("b", task="t1"))
        self.add_task(self.open_db("a"), task="foreign-repo", repo_root=self.cwd("b"))
        self.open_db("b")
        cases = {
            "foreign": {"host_worktree": self.cwd("b", task="t1")},
            "unmapped": {"host_worktree": str(self.root / "elsewhere")},
            "not the recorded task worktree": {"host_worktree": self.cwd("a", task="t2")},
            "does not belong": {"task_id": "foreign-row"},
            "recorded task": {"task_id": "foreign-repo"},
        }
        for message, overrides in cases.items():
            with self.subTest(message), self.assertRaisesRegex(ValueError, message) as caught:
                self.ingest(**overrides)
            self.assertFalse(self.runtime.exists())
            self.assert_no_trace(str(caught.exception), self.dirs["b"])
        with activate_workspace_profile(self.profiles["a"]), self.assertRaisesRegex(ValueError, "Conflicting"):
            self.ingest(database="b")
        self.assertEqual((self.stored("a"), self.stored("b")), ({}, {}))

    def test_ambiguous_worktree_is_refused(self):
        self.add_task(self.open_db("a"))
        self.write_registry({"a": [self.dirs["a"]], "b": [self.dirs["a"]]})
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            self.ingest()
        self.assertEqual(self.dump(self.open_db("a"))["token_turns"], [])

    def test_no_registry_ingests_without_a_task_row(self):
        self.registry.unlink()
        self.open_db("a")
        self.assertGreater(self.ingest(), 0)

    def test_a_refused_import_after_a_run_warns_and_does_not_raise(self):
        self.open_db("a")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            self.ingest(call=_record_container_usage)
        self.assertIn("token usage not recorded", stderr.getvalue())


class LogLifecycleTests(ProfileCase):
    def test_codex_deltas_across_profiles_and_restarts(self):
        for restarts in (True, False):
            for order in ("abc", "cba"):
                with self.subTest(restarts=restarts, order=order):
                    session = f"s-{restarts}-{order}"
                    path = self.codex / f"{session}.jsonl"
                    steps = (("a", 10_000), ("b", 15_000), ("a", 18_000))
                    for index, (owner, total) in enumerate(steps):
                        opening = [codex_meta(session, self.cwd("a"))] if index == 0 else [codex_context(self.cwd(owner))]
                        write_rows(path, [*opening, codex_tool(f"{session}-{index}"), codex_total(total)], append=index > 0)
                        if restarts or index == 2:
                            connections = {name: self.sync_fresh(name) for name in order}
                    mine = f"session_id = '{session}'"
                    self.assertEqual({name: self.total(connections[name], mine) for name in "abc"},
                                     {"a": 13_000, "b": 5_000, "c": 0})
                    self.assert_empty(connections["c"])
                    self.assert_no_trace(self.dump(connections["a"]), self.dirs["b"], f"{session}-1")
                    self.assert_no_trace(self.dump(connections["b"]), self.dirs["a"], f"{session}-0", f"{session}-2")
                    before = self.dump(connections["a"])["token_turns"]
                    self.assertEqual(self.sync(connections["a"])["turns_upserted"], 0)
                    self.assertEqual(self.dump(connections["a"])["token_turns"], before)

    def test_agy_stream_deltas_across_profiles_and_restarts(self):
        path = self.gemini / "stream.jsonl"
        for index, (owner, total) in enumerate((("a", 10_000), ("b", 15_000), ("a", 18_000))):
            write_rows(path, [agy_summary("ag", total, cwd=self.cwd(owner), model=f"gemini-{owner}")], append=index > 0)
            connections = {name: self.sync_fresh(name) for name in "abc"}
        self.assertEqual({name: self.total(connections[name]) for name in "abc"}, {"a": 13_000, "b": 5_000, "c": 0})
        self.assert_empty(connections["c"])
        self.assert_no_trace(self.dump(connections["a"]), self.dirs["b"], "gemini-b")
        self.assertEqual(self.sync(connections["a"])["turns_upserted"], 0)

    def replay(self, name, rows, *, restarts, root=None):
        """Append rows to one log; with restarts, every profile syncs again after each row."""
        path = (root or self.gemini) / f"{name}.jsonl"
        for index, row in enumerate(rows):
            write_rows(path, [row], append=index > 0)
            if restarts or index == len(rows) - 1:
                connections = {profile: self.sync_fresh(profile) for profile in "abc"}
        return connections

    def by_model(self, connection, session):
        return {row[0]: row[1:] for row in connection.execute(
            "SELECT model, SUM(input_tokens), SUM(output_tokens), SUM(total_tokens) FROM token_turns "
            "WHERE session_id = ? GROUP BY model", (session,))}

    def test_agy_models_of_two_profiles_never_mix_across_restarts(self):
        # Each profile runs its own model. A row can report every model so far, or only its own.
        steps = (("a", {"model-one": (10_000, 0)}), ("b", {"model-two": (0, 5_000)}),
                 ("a", {"model-one": (13_000, 0)}), ("b", {"model-two": (0, 9_000)}))
        for restarts in (True, False):
            for every_model in (True, False):
                with self.subTest(restarts=restarts, every_model=every_model):
                    session, rows, known = f"mm-{restarts}-{every_model}", [], {}
                    for owner, reading in steps:
                        known.update(reading)
                        rows.append(agy_models(session, known if every_model else reading, cwd=self.cwd(owner)))
                    connections = self.replay(session, rows, restarts=restarts)
                    self.assertEqual({name: self.by_model(connections[name], session) for name in "abc"}, {
                        "a": {"model-one": (13_000, 0, 13_000)}, "b": {"model-two": (0, 9_000, 9_000)}, "c": {}})
                    for name, foreign in (("a", "model-two"), ("b", "model-one")):
                        self.assert_no_trace("\n".join(connections[name].iterdump()), foreign)
                    self.assert_empty(connections["c"])
                    before = self.dump(connections["a"])["token_turns"]
                    self.assertEqual(self.sync(connections["a"])["turns_upserted"], 0)
                    self.assertEqual(self.dump(connections["a"])["token_turns"], before)

    def test_agy_model_first_used_by_another_profile_credits_only_its_new_part(self):
        for restarts in (True, False):
            with self.subTest(restarts=restarts):
                session = f"later-{restarts}"
                connections = self.replay(session, [
                    agy_models(session, {"model-one": (10_000, 0)}, cwd=self.cwd("a")),
                    agy_models(session, {"model-one": (10_000, 0), "model-two": (0, 5_000)}, cwd=self.cwd("b")),
                    agy_models(session, {"model-one": (10_000, 0), "model-two": (0, 7_000)}, cwd=self.cwd("a")),
                    agy_models(session, {"model-one": (10_000, 0), "model-two": (0, 7_500)}, cwd=self.cwd("a")),
                ], restarts=restarts)
                self.assertEqual({name: self.by_model(connections[name], session) for name in "abc"}, {
                    "a": {"model-one": (10_000, 0, 10_000), "model-two": (0, 2_500, 2_500)},
                    "b": {"model-two": (0, 5_000, 5_000)}, "c": {}})

    def test_agy_session_totals_and_model_totals_cover_each_other(self):
        both = {"model-one": (10_000, 0), "model-two": (0, 5_000)}
        rows = (
            agy_summary("mix", 10_000, cwd=self.cwd("a"), model="model-one"),
            agy_models("mix", both, cwd=self.cwd("b")),
            agy_models("mix", {**both, "model-one": (13_000, 0)}, cwd=self.cwd("a")),
            {**agy_summary("mix", 18_000, cwd=self.cwd("a"), model="model-one"),
             "usage": {"input_tokens": 13_000, "output_tokens": 5_000, "total_tokens": 18_000}},
            {**agy_summary("mix", 19_000, cwd=self.cwd("a"), model="model-one"),
             "usage": {"input_tokens": 14_000, "output_tokens": 5_000, "total_tokens": 19_000}},
        )
        connections = self.replay("mix", rows, restarts=True)
        self.assertEqual(self.by_model(connections["a"], "mix"), {"model-one": (14_000, 0, 14_000)})
        self.assertEqual(self.by_model(connections["b"], "mix"), {"model-two": (0, 5_000, 5_000)})

    def test_foreign_model_baselines_are_opaque_and_differ_between_ledgers(self):
        rows = [agy_models("ag", {"model-one": (10, 0)}, cwd=self.cwd("a")),
                agy_models("ag", {"model-one": (10, 0), "model-three": (0, 5)}, cwd=self.cwd("c")),
                agy_models("ag", {"model-one": (10, 0), "model-three": (0, 5), "model-two": (7, 0)}, cwd=self.cwd("b"))]
        connections = self.replay("ag", rows, restarts=True)

        def baselines(name):
            stored = [row[0] for row in connections[name].execute(
                "SELECT foreign_baselines FROM agy_stream_totals WHERE foreign_baselines IS NOT NULL")]
            self.assertEqual(len(stored), 1)
            return json.loads(stored[0])["models"]

        def salt(connection):
            return connection.execute("SELECT ledger_salt FROM token_sync_meta").fetchone()[0]

        salts = {name: salt(connections[name]) for name in "abc"}
        self.assertEqual(len(set(salts.values()) - {None}), 3)
        keys = [key for name in "abc" for key in baselines(name)]
        self.assertEqual((len(keys), len(set(keys))), (6, 6))  # two foreign models in each ledger
        write_rows(self.gemini / "ag.jsonl", [agy_models("ag", {"model-one": (12, 0)}, cwd=self.cwd("a"))], append=True)
        self.sync(connections["a"])
        self.assertEqual((salt(connections["a"]), self.total(connections["a"])), (salts["a"], 12))
        self.write_registry({"a": [self.dirs["a"]], "d": [self.root / "d"]})
        self.assertIsNone(salt(self.sync_fresh("d")))

    def assert_no_model_leak(self, connections, foreign):
        """No table of a profile's ledger names a model that only another profile used."""
        for name, models in foreign.items():
            self.assert_no_trace("\n".join(connections[name].iterdump()), *models)
        self.assert_empty(connections["c"])

    def test_agy_session_total_is_spent_on_the_model_that_it_named(self):
        def flat(session, total, owner, model):
            return agy_summary(session, total, cwd=self.cwd(owner), model=model)

        def split(session, owner, **readings):
            return agy_models(session, {f"model-{name}": (used, 0) for name, used in readings.items()},
                              cwd=self.cwd(owner))

        cases = {
            # The other profile's model sorts after the owned one, and before it.
            "total-then-split": (
                lambda s: [flat(s, 10_000, "a", "model-z"), split(s, "b", a=5_000, z=10_000)],
                {"a": {"model-z": 10_000}, "b": {"model-a": 5_000}}),
            "foreign-total": (
                lambda s: [split(s, "a", one=10_000), flat(s, 15_000, "b", "model-two"),
                           split(s, "a", one=12_000, two=5_000)],
                {"a": {"model-one": 12_000}, "b": {"model-two": 5_000}}),
            "totals-of-both": (
                lambda s: [flat(s, 10_000, "a", "model-one"), flat(s, 15_000, "b", "model-two"),
                           split(s, "a", one=12_000, two=5_000), flat(s, 18_000, "b", "model-two"),
                           split(s, "a", two=6_000, one=12_500)],
                {"a": {"model-one": 12_500}, "b": {"model-two": 6_000}}),
            # The total also covers a model that it did not name.
            "unnamed-foreign-model": (
                lambda s: [split(s, "a", one=10_000), flat(s, 18_000, "b", "model-two"),
                           split(s, "a", one=12_000, two=5_000, three=3_000)],
                {"a": {"model-one": 12_000}, "b": {"model-two": 8_000}}),
        }
        for name, (rows, expected) in cases.items():
            for restarts in (True, False):
                with self.subTest(name, restarts=restarts):
                    session = f"{name}-{restarts}"
                    connections = self.replay(session, rows(session), restarts=restarts)
                    self.assertEqual({owner: {model: counts[2] for model, counts in
                                              self.by_model(connections[owner], session).items()} for owner in "ab"},
                                     expected)
                    self.assert_empty(connections["c"])
                    for owner in "ab":
                        stored = {row[0] for table in ("token_turns", "agy_stream_totals", "token_file_contexts")
                                  for row in connections[owner].execute(
                                      f"SELECT model FROM {table} WHERE session_id = ?", (session,))}
                        self.assertEqual(stored - {""}, set(expected[owner]))

    def test_no_model_name_changes_how_a_session_total_is_spent(self):
        # a runs only owned. b runs named and unnamed, but its session total names only the first.
        default = "gemini-4-hydrogen"
        names = {
            "default is owned, others sort after": (default, "model-two", "model-three"),
            "default is owned, others sort before": (default, "a-two", "a-three"),
            "default is owned, others on both sides": (default, "a-two", "model-three"),
            "every name is a default": ("unknown", default, "gemini-unknown"),
            "another default is owned": ("gemini-unknown", "a-two", "model-three"),
            "default is foreign and named, owned sorts after": ("model-one", default, "model-three"),
            "default is foreign and named, owned sorts before": ("a-one", default, "model-three"),
            "default is foreign and unnamed, owned sorts after": ("model-one", "model-two", default),
            "default is foreign and unnamed, owned sorts before": ("a-one", "model-two", default),
            "no default, owned sorts first": ("a-one", "model-two", "model-three"),
            "no default, owned sorts last": ("z-one", "model-two", "model-three"),
        }
        for number, (case, (owned, named, unnamed)) in enumerate(names.items()):
            # The owned model grows less, and then more, than the model that no total named.
            for backwards, used in ((False, 12_000), (True, 12_000), (False, 30_000), (True, 30_000)):
                for restarts in (True, False):
                    with self.subTest(case, backwards=backwards, used=used, restarts=restarts):
                        session = f"names-{number}-{backwards}-{used}-{restarts}"
                        last = {owned: (used, 0), named: (5_000, 0), unnamed: (3_000, 0)}
                        rows = [agy_models(session, {owned: (10_000, 0)}, cwd=self.cwd("a")),
                                agy_summary(session, 18_000, cwd=self.cwd("b"), model=named),
                                agy_models(session, dict(reversed(last.items())) if backwards else last,
                                           cwd=self.cwd("a"))]
                        connections = self.replay(session, rows, restarts=restarts)
                        self.assertEqual({name: self.by_model(connections[name], session) for name in "abc"}, {
                            "a": {owned: (used, 0, used)}, "b": {named: (8_000, 0, 8_000)}, "c": {}})
                        self.assert_empty(connections["c"])
                        for name, model in (("a", owned), ("b", named)):
                            stored = {row[0] for table in ("token_turns", "agy_stream_totals", "token_file_contexts")
                                      for row in connections[name].execute(
                                          f"SELECT model FROM {table} WHERE session_id = ?", (session,))}
                            self.assertEqual(stored - {""}, {model})

    def test_a_session_total_is_spent_on_foreign_models_in_every_token_category(self):
        rows = [agy_models("mix", {"gemini-4-hydrogen": (10_000, 1_000)}, cwd=self.cwd("a")),
                {**agy_summary("mix", 0, cwd=self.cwd("b"), model="model-two"),
                 "usage": {"input_tokens": 14_000, "output_tokens": 5_000, "total_tokens": 19_000}},
                agy_models("mix", {"gemini-4-hydrogen": (11_000, 1_500), "model-two": (3_000, 1_000),
                                   "model-three": (1_000, 3_000)}, cwd=self.cwd("a"))]
        for restarts in (True, False):
            with self.subTest(restarts=restarts):
                session = f"mix-{restarts}"
                connections = self.replay(session, [{**row, "session_id": session} for row in rows], restarts=restarts)
                self.assertEqual(self.by_model(connections["a"], session), {"gemini-4-hydrogen": (11_000, 1_500, 12_500)})
                self.assertEqual(self.by_model(connections["b"], session), {"model-two": (4_000, 4_000, 8_000)})
                self.assert_no_model_leak(connections, {"a": ["model-two", "model-three"]})

    def test_agy_session_total_is_spent_only_once(self):
        # The first total also covers model-two, which it does not name.
        rows = [agy_summary("once", 10_000, cwd=self.cwd("a"), model="model-one"),
                agy_models("once", {"model-one": (4_000, 0), "model-two": (6_000, 0)}, cwd=self.cwd("a")),
                agy_summary("once", 12_000, cwd=self.cwd("a"), model="model-one")]
        connections = self.replay("once", rows, restarts=True)
        self.assertEqual(self.by_model(connections["a"], "once"), {"model-one": (12_000, 0, 12_000)})

    def test_legacy_agy_session_total_keeps_its_model(self):
        path = write_rows(self.gemini / "s.jsonl", [agy_summary("ag", 10_000, cwd=self.cwd("a"), model="model-z")])
        connection = self.open_db("a")
        with mock.patch.dict(os.environ, PITLOOP_PROFILES_PATH=str(self.root / "absent.toml")):
            self.sync(connection)
        for owner, readings in (("b", {"model-a": (5_000, 0), "model-z": (10_000, 0)}),
                                ("a", {"model-a": (5_000, 0), "model-z": (11_000, 0)})):
            write_rows(path, [agy_models("ag", readings, cwd=self.cwd(owner))], append=True)
            self.sync(connection)
        self.assertEqual(self.by_model(connection, "ag"), {"model-z": (11_000, 0, 11_000)})
        self.assert_no_trace("\n".join(connection.iterdump()), "model-a")

    def test_a_first_row_outside_the_profile_lends_neither_model_nor_usage(self):
        places = {"foreign": {"cwd": self.cwd("b")}, "unmapped": {"cwd": "/nowhere/app"},
                  "unresolved-hash": {"projectHash": "hash-of-another-profile"}}
        for place, where in places.items():
            for restarts in (True, False):
                with self.subTest(place, restarts=restarts):
                    session = f"{place}-{restarts}"
                    rows = [{**agy_summary(session, 100, model="secret-model"), "message_id": "m1", **where},
                            {"session_id": session, "cwd": self.cwd("a"), "message_id": "m2",
                             "usage": {"input_tokens": 5, "total_tokens": 5}}]
                    connections = self.replay(session, rows, restarts=restarts)
                    self.assertEqual(self.by_model(connections["a"], session), {"gemini-4-hydrogen": (5, 0, 5)})
                    self.assert_no_model_leak(connections, {"a": ["secret-model"]})

    def test_a_foreign_codex_model_is_not_inherited_by_an_owned_turn(self):
        def context(**payload):
            return {"type": "turn_context", "payload": payload}

        for first in ("b", None):
            for restarts in (True, False):
                with self.subTest(first=first, restarts=restarts):
                    session = f"cx-{first}-{restarts}"
                    rows = [{"type": "session_meta", "payload": {
                                "id": session, "cwd": self.cwd("b") if first else "/nowhere/app", "model": "secret-model"}},
                            codex_total(100), context(cwd=self.cwd("a")), codex_total(150),
                            context(cwd=self.cwd("b"), model="secret-model"), codex_total(250),
                            context(model="secret-model"), codex_total(300),
                            context(cwd=self.cwd("a")), codex_total(320)]
                    connections = self.replay(session, rows, restarts=restarts, root=self.codex)
                    self.assertEqual(self.by_model(connections["a"], session), {"unknown": (70, 0, 70)})
                    self.assert_no_model_leak(connections, {"a": ["secret-model"]})
        with self.subTest("a restart forgets the foreign cwd"):
            path = write_rows(self.codex / "gap.jsonl", [
                codex_meta("gap", self.cwd("a")), codex_total(100), context(cwd=self.cwd("b"), model="secret-model")])
            self.sync_fresh("a")
            write_rows(path, [context(model="secret-model"), context(cwd=self.cwd("a")), codex_total(150)], append=True)
            connection = self.sync_fresh("a")
            self.assertEqual(self.by_model(connection, "gap"), {"gpt-6": (150, 0, 150)})
            self.assert_no_trace("\n".join(connection.iterdump()), "secret-model")

    def test_a_foreign_model_name_is_not_inherited_by_an_owned_row(self):
        rows = [{**agy_summary("ag", 100, cwd=self.cwd("a"), model="model-one"), "message_id": "m1"},
                {**agy_summary("ag", 100, cwd=self.cwd("b"), model="model-two"), "message_id": "m2"},
                {"session_id": "ag", "cwd": self.cwd("a")}]
        connections = self.replay("ag", rows, restarts=False)
        self.assert_no_trace("\n".join(connections["a"].iterdump()), "model-two")

    def test_agy_message_turns_are_gated_by_the_current_cwd_after_a_restart(self):
        def message(key, cwd=None):
            return {**agy_summary("ag", 100, cwd=cwd), "message_id": key}

        path = write_rows(self.gemini / "stream.jsonl", [message("m1", self.cwd("a")), message("m2", self.cwd("b"))])
        self.sync_fresh("a")
        write_rows(path, [message("m3"), message("m4", self.cwd("a"))], append=True)
        connection = self.sync_fresh("a")
        self.assertEqual([row[0] for row in connection.execute("SELECT turn_key FROM token_turns ORDER BY turn_key")],
                         ["agy:ag:m1", "agy:ag:m4"])

    def test_usage_before_any_cwd_is_held_and_never_credited_from_a_cumulative_total(self):
        path = write_rows(self.codex / "late.jsonl", [codex_total(10_000)])
        connection = self.open_db("b")
        self.assertEqual(self.sync(connection)["turns_skipped_unmapped"], 1)
        self.assert_empty(connection)
        write_rows(path, [codex_meta("late", self.cwd("b"))], append=True)
        self.sync(connection)
        self.assert_empty(connection)
        write_rows(path, [codex_total(15_000)], append=True)
        self.sync(connection)
        self.assertEqual(self.total(connection), 5_000)

    def test_held_agy_turns_follow_the_first_known_cwd(self):
        message = {**agy_summary("ag", 100), "message_id": "m1"}
        path = write_rows(self.gemini / "stream.jsonl", [message])
        connections = {name: self.sync_fresh(name) for name in "ab"}
        for connection in connections.values():
            self.assert_empty(connection)
        write_rows(path, [{"session_id": "ag", "cwd": self.cwd("a")}], append=True)
        connections = {name: self.sync_fresh(name) for name in "ab"}
        self.assertEqual(self.total(connections["a"]), 100)
        self.assert_empty(connections["b"])

    def test_first_reading_of_a_resumed_session_credits_only_its_own_turn(self):
        write_rows(self.codex / "resumed.jsonl", [codex_meta("r", self.cwd("a")), codex_total(15_000, last=2_000)])
        self.assertEqual(self.total(self.sync_fresh("a")), 2_000)

    def test_late_growth_rotation_and_truncation(self):
        path = write_rows(self.claude / "x.jsonl", [claude_turn(self.cwd("b"), message="b1")])
        connection = self.open_db("a")
        self.sync(connection)
        self.assert_empty(connection)
        write_rows(path, [claude_turn(self.cwd("a"), message="a1")], append=True)
        self.assertEqual(self.sync(connection)["turns_upserted"], 1)
        with self.subTest("rotated to a new inode"):
            replacement = write_rows(self.claude / "new.tmp", [claude_turn(self.cwd("a"), message="a2"),
                                                               claude_turn(self.cwd("b"), message="b2")])
            os.replace(replacement, path)
            self.sync(connection)
            self.assertEqual(self.total(connection), 200)
        with self.subTest("truncated"):
            write_rows(path, [claude_turn(self.cwd("a"), message="a3")])
            self.sync(connection)
            self.assertEqual(self.total(connection), 300)
        self.assertEqual(self.sync(connection), {"files_scanned": 0, "turns_upserted": 0, "parse_errors": 0,
                                                 "turns_skipped_foreign": 0, "turns_skipped_unmapped": 0})
        self.assert_no_trace(self.dump(connection), self.dirs["b"])

    def test_legacy_watermark_and_foreign_context_are_not_trusted(self):
        path = write_rows(self.codex / "s.jsonl", [codex_meta("s", self.cwd("a")), codex_total(10_000),
                                                   codex_context(self.cwd("b")), codex_total(15_000)])
        connection = self.open_db("a")
        self.sync(connection, claude_projects_dir=self.root / "none", codex_sessions_dirs=[self.root / "none"])
        info = path.stat()
        # Exactly what the old code left: the whole session under its last (foreign) cwd.
        connection.execute("INSERT INTO token_watermarks VALUES (?, ?, ?, ?)",
                           (str(path), info.st_ino, info.st_size, iso(NOW)))
        connection.execute("INSERT INTO token_file_contexts (file_path, session_id, cwd, model) VALUES (?, 's', ?, 'gpt-6')",
                           (str(path), self.cwd("b")))
        self.add_turn(connection, "codex:s", self.cwd("b"), tokens=15_000, harness="codex", session="s")
        write_rows(path, [codex_total(17_000), codex_context(self.cwd("a")), codex_total(18_000)], append=True)
        self.sync(connection)
        self.assertEqual(self.total(connection, "turn_key = 'codex:s'"), 15_000)  # left for the repair packet
        report = get_token_report(connection, now=NOW)
        self.assertEqual((report["totals"]["total_tokens"], report["excluded_foreign_rows"]), (11_000, 1))
        self.assert_no_trace(report, self.dirs["b"])

    def test_legacy_owned_codex_total_is_not_counted_twice(self):
        path = write_rows(self.codex / "s.jsonl", [codex_meta("s", self.cwd("a")), codex_total(10_000)])
        connection = self.open_db("a")
        self.add_turn(connection, "codex:s", self.cwd("a"), tokens=10_000, harness="codex", session="s")
        self.sync(connection)
        self.assertEqual(self.total(connection), 10_000)
        write_rows(path, [codex_total(12_500)], append=True)
        self.sync(connection)
        self.assertEqual(self.total(connection), 12_500)

    def test_legacy_owned_agy_total_grows_without_double_counting(self):
        path = write_rows(self.gemini / "s.jsonl", [agy_summary("ag", 1_000, cwd=self.cwd("a"))])
        connection = self.open_db("a")
        with mock.patch.dict(os.environ, PITLOOP_PROFILES_PATH=str(self.root / "absent.toml")):
            self.sync(connection)
        write_rows(path, [agy_summary("ag", 1_600)], append=True)
        self.sync(connection)
        self.assertEqual(self.total(connection), 1_600)

    def test_every_harness_stores_only_owned_sessions(self):
        for name in ("a", "b"):
            write_rows(self.claude / f"{name}.jsonl", [claude_turn(self.cwd(name), session=f"cl-{name}")])
            write_rows(self.codex / f"{name}.jsonl", [codex_meta(f"cx-{name}", self.cwd(name)), codex_total(100)])
            write_agy_db(self.gemini / f"{name}.db", f"db-{name}", self.cwd(name), tokens=95)
            (self.gemini / f"session-{name}.json").write_text(json.dumps({
                "sessionId": f"gj-{name}", "cwd": self.cwd(name),
                "messages": [{"id": "1", "model": "gemini-pro", "tokens": {"input": 100, "total": 100}}]}))
            write_rows(self.gemini / f"{name}.jsonl", [agy_summary(f"st-{name}", 100, cwd=self.cwd(name))])
        write_agy_db(self.gemini / "unknown.db", "db-unknown", None)
        for name, other in (("a", "b"), ("b", "a")):
            with self.subTest(name):
                connection = self.open_db(name)
                summary = self.sync(connection)
                self.assertEqual((summary["turns_upserted"], summary["turns_skipped_foreign"],
                                  summary["turns_skipped_unmapped"]), (5, 5, 1))
                self.assertEqual(self.total(connection), 500)
                sessions = {row[0] for row in connection.execute("SELECT session_id FROM token_turns")}
                self.assertEqual(sessions, {f"{kind}-{name}" for kind in ("cl", "cx", "db", "gj", "st")})
                self.assert_no_trace(self.dump(connection), self.dirs[other], "db-unknown",
                                     *(f"{kind}-{other}" for kind in ("cl", "cx", "db", "gj", "st")))
                self.assertEqual(self.sync(connection)["turns_upserted"], 0)
        connection = self.sync_fresh("c")
        self.assert_empty(connection)

    def test_cursor_is_read_under_the_write_lock(self):
        write_rows(self.gemini / "s.jsonl", [agy_summary("ag", 100, cwd=self.cwd("a"))])
        connection, rival = self.open_db("a"), self.open_db("a")
        rival.execute("PRAGMA busy_timeout = 0")
        attempts = []

        def load(scan, session_id, original=tokens._ProfileScan._load_agy_cursor):
            with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                rival.execute("BEGIN IMMEDIATE")
            attempts.append(session_id)
            return original(scan, session_id)

        with mock.patch.object(tokens._ProfileScan, "_load_agy_cursor", load):
            self.sync(connection)
        self.assertEqual((attempts, self.total(connection)), (["ag"], 100))

    def test_gemini_hash_map_holds_only_owned_paths(self):
        connection = self.open_db("a")
        self.add_task(connection, task="foreign", worktree=self.cwd("b", task="x"), repo_root=self.cwd("b"))
        self.add_turn(connection, "k1", self.cwd("b"))
        self.add_turn(connection, "k2", self.cwd("a"))
        for name in ("a", "b"):
            (self.gemini / f"hash-{name}").mkdir()
            (self.gemini / f"hash-{name}" / ".project_root").write_text(self.cwd(name))
        mapping = _build_gemini_project_hash_map(connection, [self.gemini], resolve_telemetry_scope(connection))
        self.assertEqual(mapping["hash-a"], self.cwd("a"))
        self.assert_no_trace(mapping, self.dirs["b"], "hash-b")

    def test_unresolved_project_hash_does_not_inherit_the_previous_cwd(self):
        write_rows(self.gemini / "s.jsonl", [
            {**agy_summary("ag", 100, cwd=self.cwd("a")), "message_id": "m1", "projectHash": "hash-a"},
            {**agy_summary("ag", 100), "message_id": "m2", "projectHash": "hash-a"},
            {**agy_summary("ag", 100), "message_id": "m3", "projectHash": "hash-of-another-profile"},
        ])
        self.assertEqual(self.total(self.sync_fresh("a")), 200)


class FreshnessTests(ProfileCase):
    def status(self, connection, now=NOW):
        return get_telemetry_freshness(connection, now=now)["status"]

    def test_full_check_with_no_new_data_moves_only_last_checked_at(self):
        write_rows(self.claude / "a.jsonl", [claude_turn(self.cwd("a"))])
        connection = self.open_db("a")
        self.assertEqual(self.status(connection), "never_synced")
        self.sync(connection)
        first = get_telemetry_freshness(connection, now=NOW)
        self.assertEqual((first["status"], first["last_checked_at"], first["last_data_at"]), ("fresh", iso(NOW), iso(NOW)))
        later = NOW + timedelta(minutes=20)
        self.assertEqual(self.status(connection, later), "stale")
        self.sync(connection, now=later)
        second = get_telemetry_freshness(connection, now=later)
        self.assertEqual((second["status"], second["last_checked_at"], second["last_data_at"]),
                         ("fresh", iso(later), iso(NOW)))

    def test_boundary_of_the_window_and_clock_skew(self):
        connection = self.open_db("a")
        self.sync(connection)
        for offset, expected in ((900, "fresh"), (901, "stale"), (-1, "fresh"), (-60, "stale")):
            with self.subTest(offset=offset):
                self.assertEqual(self.status(connection, NOW + timedelta(seconds=offset)), expected)

    def test_subset_scans_store_data_but_never_certify(self):
        write_rows(self.claude / "a.jsonl", [claude_turn(self.cwd("a"))])
        subsets = {
            "bounded": {"max_age_days": 2}, "flagged": {"is_subset_sync": True},
            "one harness": {"codex_sessions_dirs": None, "gemini_dirs": None},
            "empty harness": {"codex_sessions_dirs": []},
        }
        for name, options in subsets.items():
            with self.subTest(name), contextlib.closing(sqlite3.connect(":memory:")) as connection:
                connection.executescript(SQLITE_DDL)
                self.assertEqual(self.sync(connection, profile="a", **options)["turns_upserted"], 1)
                fresh = get_telemetry_freshness(connection, now=NOW)
                self.assertEqual((fresh["status"], fresh["last_checked_at"]), ("never_synced", None))
                self.assertEqual(fresh["last_data_at"], iso(NOW))
        connection = self.open_db("a")
        self.sync(connection)
        later = NOW + timedelta(hours=1)
        self.sync(connection, now=later, max_age_days=2)
        self.assertEqual(self.status(connection, later), "stale")
        self.assertEqual(get_telemetry_freshness(connection, now=later)["last_checked_at"], iso(NOW))

    def test_budget_sync_is_a_subset_even_with_every_root(self):
        connection = self.open_db("a")
        sync_budget_tokens(connection, claude_projects_dir=self.claude, codex_sessions_dir=self.codex,
                           gemini_dirs=[self.gemini], max_age_days=90)
        self.assertEqual(self.status(connection), "never_synced")

    def test_legacy_watermarks_prove_nothing_even_after_a_subset_scan(self):
        connection = self.open_db("a")
        connection.execute("INSERT INTO token_watermarks VALUES ('/old/x.jsonl', 1, 1, ?)", (iso(NOW),))
        connection.commit()
        fresh = get_telemetry_freshness(connection, now=NOW)
        self.assertEqual((fresh["status"], fresh["last_watermark_at"]), ("legacy_unverified", iso(NOW)))
        self.sync(connection, is_subset_sync=True)
        self.assertEqual(self.status(connection), "legacy_unverified")

    def test_parse_errors_are_partial_until_a_clean_full_check(self):
        path = write_rows(self.claude / "a.jsonl", [claude_turn(self.cwd("a"))])
        with path.open("a") as stream:
            stream.write("{broken\n")
        connection = self.open_db("a")
        self.sync(connection)
        fresh = get_telemetry_freshness(connection, now=NOW)
        self.assertEqual((fresh["status"], fresh["last_checked_at"]), ("partial", None))
        self.assert_no_trace(fresh["last_error"], self.root)
        self.sync(connection)
        self.assertEqual(self.status(connection), "fresh")

    def test_a_damaged_line_in_another_profiles_log_is_not_this_profiles_gap(self):
        path = write_rows(self.claude / "b.jsonl", [claude_turn(self.cwd("b"))])
        with path.open("a") as stream:
            stream.write("{broken\n")
        self.assertEqual(self.status(self.sync_fresh("a")), "fresh")
        self.assertEqual(self.status(self.sync_fresh("b")), "partial")

    def test_unreadable_root_is_partial(self):
        locked = self.claude / "locked"
        locked.mkdir()
        if os.geteuid() != 0:
            locked.chmod(0)
            self.addCleanup(locked.chmod, 0o700)
            refusal = contextlib.nullcontext()
        else:  # Root can read every directory, so the refusal is simulated.
            def scandir(path, original=os.scandir):
                if Path(path) == locked:
                    raise PermissionError(13, "Permission denied", str(path))
                return original(path)

            refusal = mock.patch("os.scandir", scandir)
        with refusal:
            connection = self.sync_fresh("a")
        fresh = get_telemetry_freshness(connection, now=NOW)
        self.assertEqual((fresh["status"], fresh["last_error"]), ("partial", "1 unreadable log locations"))

    def test_failed_scan_rolls_back_and_is_recorded(self):
        write_rows(self.claude / "a.jsonl", [claude_turn(self.cwd("a"))])
        connection = self.open_db("a")
        self.sync(connection, claude_projects_dir=self.root / "none")
        with mock.patch("pitloop.tokens._supersede_recut_turns", side_effect=RuntimeError(f"at {self.root}")):
            with self.assertRaises(RuntimeError):
                self.sync(connection)
        fresh = get_telemetry_freshness(connection, now=NOW)
        self.assertEqual((fresh["status"], fresh["last_error"]), ("failed", "RuntimeError"))
        self.assert_empty(connection)


class AttributionTests(ProfileCase):
    def attribution(self, connection, now=NOW):
        return get_task_attribution_status(connection, "app", "t1", now=now)

    def test_states_with_and_without_owned_turns(self):
        worktree = self.cwd("a", task="t1")
        for turns, expected in ((1, ("matched_stale", "matched_fresh", "matched_stale", "matched_stale")),
                                (0, ("stale", "missing", "stale", "partial"))):
            with self.subTest(turns=turns), contextlib.closing(sqlite3.connect(":memory:")) as connection:
                connection.executescript(SQLITE_DDL)
                os.environ["PITLOOP_PROFILE"] = "a"
                self.add_task(connection)
                self.add_turn(connection, "foreign", self.cwd("b", task="t1"))
                if turns:
                    self.add_turn(connection, "owned", worktree)
                observed = [self.attribution(connection)]
                self.sync(connection)
                observed.append(self.attribution(connection))
                observed.append(self.attribution(connection, NOW + timedelta(hours=1)))
                connection.execute("UPDATE token_sync_meta SET last_status = 'partial'")
                observed.append(self.attribution(connection))
                self.assertEqual(tuple(observed), expected)

    def test_a_check_in_the_same_instant_as_the_activity_is_not_after_it(self):
        connection = self.open_db("a")
        self.add_task(connection, updated=iso(NOW))
        self.sync(connection)
        self.assertEqual(self.attribution(connection), "stale")
        self.sync(connection, now=NOW + timedelta(seconds=1))
        self.assertEqual(self.attribution(connection, NOW + timedelta(seconds=1)), "missing")

    def test_unreadable_activity_or_turns_are_unknown(self):
        connection = self.open_db("a")
        self.assertEqual(self.attribution(connection), "unknown")
        self.add_task(connection, updated="not a time")
        self.add_turn(connection, "owned", self.cwd("a", task="t1"))
        self.sync(connection)
        self.assertEqual(self.attribution(connection), "unknown")
        connection.execute("UPDATE tasks SET updated_at = ?", (iso(NOW - timedelta(hours=1)),))
        connection.execute("DROP TABLE token_turns")
        self.assertEqual(self.attribution(connection), "unknown")


class BudgetTests(ProfileCase):
    CAP = BudgetSpec(enabled=True, max_total_tokens=1_000, max_cost_usd=100.0)

    def evaluate(self, connection, **options):
        return evaluate_task_budget(connection, "app", "t1", spec=self.CAP, now=NOW, **options)

    def prepare(self, connection, state):
        """Put the ledger in one telemetry state for a task whose last activity is 30 minutes old."""
        self.add_task(connection, updated="garbage" if state == "unknown" else None)
        if state != "never":
            self.sync(connection, now=NOW - timedelta(hours=2) if state == "stale" else NOW)
        if state == "partial":
            connection.execute("UPDATE token_sync_meta SET last_status = 'partial'")
            connection.commit()

    def test_observed_breach_fires_in_every_telemetry_state(self):
        for state, expected in (("fresh", "matched_fresh"), ("stale", "matched_stale"), ("never", "matched_stale"),
                                ("partial", "matched_stale"), ("unknown", "unknown")):
            with self.subTest(state), contextlib.closing(sqlite3.connect(":memory:")) as connection:
                connection.executescript(SQLITE_DDL)
                os.environ["PITLOOP_PROFILE"] = "a"
                self.prepare(connection, state)
                self.add_turn(connection, "owned", self.cwd("a", task="t1"), tokens=1_001)
                status = self.evaluate(connection)
                self.assertEqual((status.within_budget, status.telemetry_status), (False, expected))
                self.assertTrue(status.reason.startswith("budget cap hit: "))

    def test_zero_turns_are_never_reported_as_verified_spend(self):
        for state, expected in (("fresh", "missing"), ("stale", "stale"), ("never", "stale"),
                                ("partial", "partial"), ("unknown", "unknown")):
            for spec in (self.CAP, BudgetSpec(enabled=False)):
                with self.subTest(state, enabled=spec.enabled), \
                        contextlib.closing(sqlite3.connect(":memory:")) as connection:
                    connection.executescript(SQLITE_DDL)
                    os.environ["PITLOOP_PROFILE"] = "a"
                    self.prepare(connection, state)
                    self.add_turn(connection, "foreign", self.cwd("b", task="t1"), tokens=50_000)
                    status = evaluate_task_budget(connection, "app", "t1", spec=spec, now=NOW)
                    self.assertEqual((status.within_budget, status.total_tokens, status.telemetry_status),
                                     (True, 0, expected))
                    self.assertIn(f"telemetry {expected}: observed 0 tokens is unverified", status.reason)
                    self.assertNotIn("$0.0000", status.reason)
                    self.assertNotIn("within budget", status.reason)

    def test_under_cap_reason_says_whether_the_usage_is_proven(self):
        connection = self.open_db("a")
        self.add_task(connection)
        self.add_turn(connection, "owned", self.cwd("a", task="t1"), tokens=10)
        self.assertIn("unverified lower bound", self.evaluate(connection).reason)
        self.sync(connection)
        self.assertNotIn("telemetry", self.evaluate(connection).reason)

    def test_recut_task_counts_only_the_current_attempt(self):
        worktree = self.cwd("a", task="t1")
        old, new = iso(NOW - timedelta(hours=5)), iso(NOW - timedelta(minutes=50))
        for by_events in (True, False):
            with self.subTest(by_events=by_events), contextlib.closing(sqlite3.connect(":memory:")) as connection:
                connection.executescript(SQLITE_DDL)
                os.environ["PITLOOP_PROFILE"] = "a"
                self.add_task(connection, attempt=2, started=iso(NOW - timedelta(hours=1)))
                if by_events:
                    self.add_cut(connection, NOW - timedelta(hours=6))
                    self.add_cut(connection, NOW - timedelta(hours=1))
                self.add_turn(connection, "attempt-1", worktree, tokens=9_000, ts=old)
                self.add_turn(connection, "retired", worktree, tokens=9_000, ts=new, superseded=1)
                status = self.evaluate(connection)
                self.assertEqual((status.total_tokens, status.within_budget, status.telemetry_status), (0, True, "stale"))
                self.add_turn(connection, "attempt-2", worktree, tokens=1_001, ts=new)
                status = self.evaluate(connection)
                self.assertEqual((status.total_tokens, status.within_budget), (1_001, False))

    def test_enforcement_syncs_owned_usage_and_stops_the_task(self):
        write_rows(self.claude / "a.jsonl", [claude_turn(self.cwd("a", task="t1"), tokens=600)])
        write_rows(self.claude / "b.jsonl", [claude_turn(self.cwd("b", task="t1"), message="m2", tokens=600)])
        self.add_task(self.open_db("a"), state="running")
        roots = {"claude_projects_dir": self.claude, "codex_sessions_dir": self.codex, "gemini_dirs": [self.gemini]}
        with TaskStateMachine(self.root / "db" / "a.db") as machine:
            self.assertEqual(enforce_task_budget(machine, "app", "t1", spec=self.CAP, **roots).total_tokens, 600)
            write_rows(self.claude / "a.jsonl", [claude_turn(self.cwd("a", task="t1"), message="m3", tokens=600)], append=True)
            with self.assertRaises(BudgetExceededError):
                enforce_task_budget(machine, "app", "t1", spec=self.CAP, **roots)

    def test_unresolvable_ledger_blocks_an_enabled_budget_and_stays_advisory_otherwise(self):
        connection = sqlite3.connect(self.root / "stray.db")
        self.addCleanup(connection.close)
        connection.executescript(SQLITE_DDL)
        with self.assertRaises(ValueError):
            self.evaluate(connection)
        status = evaluate_task_budget(connection, "app", "t1", now=NOW)
        self.assertEqual((status.within_budget, status.telemetry_status), (True, "unknown"))
        self.assertIn("unverified", status.reason)


class MixedLedgerReaderTests(ProfileCase):
    """Each reader of a pre-isolation ledger: owned rows count 300, everything else is excluded."""

    def setUp(self):
        super().setUp()
        self.connection = self.open_db("a")
        self.seed_mixed(self.connection)

    def test_tokens_report_and_today_summary(self):
        report = get_token_report(self.connection, now=NOW)
        self.assertEqual((report["totals"]["total_tokens"], report["excluded_foreign_rows"]), (300, 3))
        self.assertEqual([row["total_tokens"] for row in report["top_tasks"]], [300])
        self.assertEqual(report["freshness"]["status"], "never_synced")
        self.assertEqual(report["task_attribution"], {"matched_stale": 1})
        today = get_today_telemetry(self.connection, now=NOW)
        self.assertEqual((today.today_total_tokens, today.freshness_status, today.last_synced_at,
                          today.excluded_foreign_rows), (300, "never_synced", None, 3))
        self.assert_no_trace([report, today.to_dict()], self.dirs["b"], "foreign-session")

    def test_insights(self):
        report = build_insights_report(self.connection, now_iso=iso(NOW))
        tokens = report["tokens_and_cost"]
        self.assertEqual(tokens["total_tokens"], 300)
        self.assertEqual(tokens["tool_buckets"]["shell_test"]["calls"], 1)
        self.assertEqual((report["excluded_foreign_rows"], report["excluded_foreign_tool_rows"]), (3, 1))
        self.assertEqual(report["telemetry_freshness"]["status"], "never_synced")
        self.assertEqual(report["task_attribution_coverage"], {"matched_stale": 1})
        text = render_insights_text(report)
        self.assertIn("telemetry never_synced: totals are an unverified lower bound", text)
        self.assertIn("4 rows outside this profile excluded", text)
        self.assert_no_trace([report, text], self.dirs["b"], "foreign-session")

    def test_budgets(self):
        status = evaluate_task_budget(self.connection, "app", "t1", now=NOW,
                                      spec=BudgetSpec(enabled=True, max_total_tokens=300, max_cost_usd=100.0))
        self.assertEqual((status.total_tokens, status.within_budget, status.telemetry_status),
                         (300, True, "matched_stale"))

    def add_outcomes(self):
        """Three resolved runs; only t1 has any token row."""
        for task in ("t2", "t3"):
            self.add_task(self.connection, task=task)
        self.connection.execute("UPDATE tasks SET state = 'failed'")
        self.connection.commit()

    def test_evals(self):
        self.add_outcomes()
        row = evaluate_harness_suite(self.connection, harnesses=("claude",))["scorecard"][0]
        self.assertEqual((row["n_runs"], row["mean_tokens"], row["attribution_coverage"]), (3, 300.0, 0.3333))

    def test_routing_calibration(self):
        self.add_outcomes()
        row = calibrate_routing(self.connection)["recommendations"]["app"]["scores"][0]
        self.assertEqual((row["n_runs"], row["mean_tokens"]), (3, 300.0))

    def test_router(self):
        self.add_outcomes()
        self.assertEqual(suggest_route(self.connection, project="app").metrics["claude"]["avg_tokens"], 300)
        with contextlib.closing(sqlite3.connect(self.root / "stray.db")) as stray:
            self.connection.backup(stray)
            self.assertIsNone(suggest_route(stray, project="app").metrics["claude"]["avg_tokens"])

    def test_otel(self):
        self.add_turn(self.connection, "retired", self.cwd("a", task="t1"), tokens=40, superseded=1)
        spans = build_task_spans(self.connection, "app", "t1", now=NOW)
        attributes = spans[0].attributes
        self.assertEqual(attributes["ocx.tokens.total"], 300)
        self.assertEqual((attributes["pitloop.telemetry.freshness"], attributes["pitloop.telemetry.attribution"]),
                         ("never_synced", "matched_stale"))
        self.assert_no_trace(json.dumps([span.to_dict() for span in spans]), self.dirs["b"], "foreign-session")

    def test_state_machine_snapshot_and_supersession(self):
        self.add_cut(self.connection, NOW - timedelta(hours=6))
        self.add_cut(self.connection, NOW - timedelta(minutes=30))
        with TaskStateMachine(self.root / "db" / "a.db") as machine:
            telemetry = machine.build_snapshot(now_iso=iso(NOW)).telemetry
        self.assertEqual((telemetry.today_total_tokens, telemetry.freshness_status, telemetry.excluded_foreign_rows),
                         (300, "never_synced", 3))
        superseded = {row[0] for row in self.connection.execute("SELECT turn_key FROM token_turns WHERE superseded = 1")}
        self.assertEqual(superseded, {"old-owned", "new-owned"})

    def test_snapshot_of_a_ledger_with_only_foreign_rows_has_no_usage(self):
        self.connection.execute("DELETE FROM token_turns WHERE turn_key LIKE '%owned'")
        self.connection.commit()
        with TaskStateMachine(self.root / "db" / "a.db") as machine:
            telemetry = machine.build_snapshot(now_iso=iso(NOW)).telemetry
        self.assertEqual((telemetry.today_total_tokens, telemetry.excluded_foreign_rows), (0, 3))

    def test_snapshot_of_an_unresolvable_ledger_publishes_state_without_usage(self):
        stray = self.root / "stray.db"
        with contextlib.closing(sqlite3.connect(stray)) as copy:
            self.connection.backup(copy)
        with TaskStateMachine(stray) as machine:
            self.assertIsNone(machine.build_snapshot(now_iso=iso(NOW)).telemetry)

    def run_cli(self, *arguments):
        os.environ.update(PITLOOP_CLAUDE_PROJECTS_DIR=str(self.claude), PITLOOP_CODEX_SESSIONS_DIRS=str(self.codex),
                          PITLOOP_GEMINI_DIRS=str(self.gemini))
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(["-P", "a", *arguments])
        self.assertEqual(code, 0, stderr.getvalue())
        return stdout.getvalue()

    def test_cli_tokens_and_insights(self):
        payload = json.loads(self.run_cli("tokens", "--no-sync", "--json"))
        self.assertEqual((payload["profile"], payload["report"]["totals"]["total_tokens"],
                          payload["report"]["excluded_foreign_rows"]), ("a", 300, 3))
        text = self.run_cli("tokens", "--no-sync")
        self.assertIn("telemetry never_synced: totals are an unverified lower bound", text)
        self.assertIn("3 rows outside this profile excluded · tasks: 1 matched_stale", text)
        self.assertIn("telemetry fresh", self.run_cli("tokens"))
        self.assertIn("unparsable", self.damaged_sync())
        insights = json.loads(self.run_cli("insights", "--no-sync", "--json", "--since", "3650d"))["report"]
        self.assertEqual((insights["tokens_and_cost"]["total_tokens"], insights["excluded_foreign_rows"]), (300, 3))
        self.assert_no_trace([payload, text, insights], self.dirs["b"], "foreign-session")

    def test_cli_budget_check_never_prints_an_unproven_zero(self):
        text = self.run_cli("budget-check", "t1", "--project", "app")
        self.assertIn("300/", text)
        self.connection.execute("DELETE FROM token_turns WHERE turn_key LIKE '%owned'")
        self.connection.commit()
        text = self.run_cli("budget-check", "t1", "--project", "app")
        self.assertIn("no verified usage (telemetry stale)", text)
        self.assertNotIn("$0.0000", text)

    def test_cli_sync_of_an_unresolvable_ledger_keeps_state_and_drops_usage(self):
        stray, state = self.root / "stray.db", self.root / "state.json"
        with contextlib.closing(sqlite3.connect(stray)) as copy:
            self.connection.backup(copy)
        stderr = io.StringIO()
        with mock.patch("pitloop.cli.list_herdr_agents", return_value=[]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(stderr), \
                contextlib.chdir(self.root):
            code = cli.main(["sync", "--db", str(stray), "--state-out", str(state), "--logs-dir", str(self.root / "none")])
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn("token telemetry skipped", stderr.getvalue())
        self.assertIsNone(json.loads(state.read_text()).get("telemetry"))

    def damaged_sync(self):
        (self.claude / "broken.jsonl").write_text("{broken\n")
        text = self.run_cli("tokens")
        self.assertIn("telemetry partial", text)
        return text


class InstalledWheelTests(ProfileCase):
    def test_two_profiles_stay_separate_with_the_installed_command(self):
        import test_v16_m07_installed_wheel_gate as wheel_gate

        wheel_gate.install_wheel(wheel_gate.build_wheel(self.root), self.root / "venv")
        now = datetime.now(timezone.utc)
        for name in ("a", "b"):
            write_rows(self.claude / f"{name}.jsonl", [claude_turn(
                self.cwd(name), session=f"session-{name}", tokens=100 if name == "a" else 250, ts=iso(now))])
        outside = self.root / "outside"
        outside.mkdir()
        environment = {
            "PATH": "/usr/bin:/bin", "HOME": str(self.home), "TMPDIR": str(self.root),
            "PITLOOP_PROFILES_PATH": str(self.registry), "PITLOOP_CLAUDE_PROJECTS_DIR": str(self.claude),
            "PITLOOP_CODEX_SESSIONS_DIRS": str(self.codex), "PITLOOP_GEMINI_DIRS": str(self.gemini),
        }
        for name, other, tokens in (("a", "b", 100), ("b", "a", 250)):
            with self.subTest(name):
                done = subprocess.run(
                    [str(self.root / "venv" / "bin" / "pitloop"), "-P", name, "tokens", "--json"],
                    cwd=outside, env=environment, capture_output=True, text=True, timeout=120)
                self.assertEqual(done.returncode, 0, done.stderr)
                payload = json.loads(done.stdout)
                self.assertEqual(payload["profile"], name)
                self.assertEqual(payload["report"]["totals"]["total_tokens"], tokens)
                self.assertEqual(payload["report"]["freshness"]["status"], "fresh")
                self.assertEqual(payload["sync"]["turns_skipped_foreign"], 1)
                self.assert_no_trace(done.stdout, self.dirs[other], f"session-{other}")


if __name__ == "__main__":
    unittest.main()
