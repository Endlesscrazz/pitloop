"""Tests for native token logs, byte watermarks, attribution, and reports."""

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ocx.schema import SQLITE_DDL, TokenSummary
from ocx.tokens import (
    attribute_cwd,
    default_claude_projects_dir,
    default_codex_sessions_dirs,
    get_today_telemetry,
    get_token_report,
    sync_token_logs,
)

WORKTREE = "/tmp/work/projects/repo-alpha/.claude/worktrees/task-001"
TIMESTAMP = "2026-12-02T12:00:00Z"
ZERO_SYNC = {"files_scanned": 0, "turns_upserted": 0, "parse_errors": 0}


def claude_row(
    message_id="message-001", *, session_id="session-001", output_tokens=20,
    input_tokens=100, cache_create=10, cache_read=50, thinking_tokens=5,
    cwd=WORKTREE, timestamp=TIMESTAMP, model="model-a", sidechain=False,
):
    return {
        "type": "assistant", "sessionId": session_id, "cwd": cwd,
        "timestamp": timestamp, "isSidechain": sidechain,
        "message": {
            "id": message_id, "model": model,
            "usage": {
                "input_tokens": input_tokens,
                "cache_creation_input_tokens": cache_create,
                "cache_read_input_tokens": cache_read,
                "output_tokens": output_tokens,
                "output_tokens_details": {"thinking_tokens": thinking_tokens},
            },
        },
    }


def codex_meta(session_id="session-002", cwd=WORKTREE):
    return {
        "type": "session_meta",
        "payload": {"id": session_id, "cwd": cwd, "timestamp": TIMESTAMP},
    }


def codex_usage(
    input_tokens=200, cached_input=80, output_tokens=40, *,
    cache_write=0, reasoning=10, total_tokens=None, timestamp=TIMESTAMP,
):
    total = {
        "input_tokens": input_tokens, "cached_input_tokens": cached_input,
        "cache_write_input_tokens": cache_write, "output_tokens": output_tokens,
        "reasoning_output_tokens": reasoning,
        "total_tokens": input_tokens + output_tokens if total_tokens is None else total_tokens,
    }
    return {
        "timestamp": timestamp, "type": "event_msg",
        "payload": {"type": "token_count", "info": {"total_token_usage": total}},
    }


class TokenTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ocx-token-tests-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.claude = self.root / "claude-projects"
        self.codex = self.root / "codex-sessions"
        self.claude.mkdir()
        self.codex.mkdir()
        self.database = self.root / "tokens.db"
        self.connection = sqlite3.connect(self.database)
        self.connection.executescript(SQLITE_DDL)
        self.addCleanup(lambda: self.connection.close())

    def write_rows(self, path, rows, *, append=False):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a" if append else "w", encoding="utf-8") as stream:
            for row in rows:
                stream.write(json.dumps(row) + "\n")
        return path

    def sync(self, **options):
        return sync_token_logs(
            self.connection, claude_projects_dir=self.claude,
            codex_sessions_dirs=[self.codex], gemini_dirs=options.pop("gemini_dirs", ()), **options,
        )

    def turns(self):
        cursor = self.connection.execute("SELECT * FROM token_turns ORDER BY turn_key")
        names = [column[0] for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor]

    def watermark(self, path):
        return self.connection.execute(
            "SELECT inode, byte_offset FROM token_watermarks WHERE file_path = ?",
            (str(path.absolute()),),
        ).fetchone()

    def add_shunt(self, tokens_saved, *, project="repo-alpha", timestamp=TIMESTAMP):
        self.connection.execute(
            "INSERT INTO shunt_events (ts, action, tool_name, tokens_saved, project) "
            "VALUES (?, 'block_redirect', 'Read', ?, ?)",
            (timestamp, tokens_saved, project),
        )
        self.connection.commit()

    def test_default_claude_directory_and_environment_override(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
            Path, "home", return_value=Path("/tmp/work"),
        ):
            self.assertEqual(default_claude_projects_dir(), Path("/tmp/work/.claude/projects"))
            with patch.dict(os.environ, {"OCX_CLAUDE_PROJECTS_DIR": "/tmp/logs/claude"}):
                self.assertEqual(default_claude_projects_dir(), Path("/tmp/logs/claude"))

    def test_default_codex_directories_include_only_existing_roots(self):
        profile = self.root / "profile"
        profile.mkdir()
        env = {"HOME": str(self.root), "PITLOOP_CONFIG_PATH": str(profile / "config.json")}
        with patch.dict(os.environ, env, clear=True), patch.object(
            Path, "home", return_value=self.root,
        ):
            primary = self.root / ".codex" / "sessions"
            secondary = self.root / "extra-codex" / "sessions"
            self.assertEqual(default_codex_sessions_dirs(), [])
            secondary.mkdir(parents=True)
            self.assertEqual(default_codex_sessions_dirs(), [])  # not listed by the profile
            (profile / "workflow.toml").write_text(
                '[tokens]\ncodex_sessions_dirs = ["~/extra-codex/sessions", "~/extra-codex/sessions", '
                '"~/missing/sessions", "~/.codex/sessions"]\n', encoding="utf-8",
            )
            self.assertEqual(default_codex_sessions_dirs(), [secondary])
            primary.mkdir(parents=True)
            self.assertEqual(default_codex_sessions_dirs(), [primary, secondary])

    def test_codex_directory_environment_is_colon_separated(self):
        with patch.dict(os.environ, {
            "OCX_CODEX_SESSIONS_DIRS": "/tmp/logs/account-one::/tmp/logs/account-two",
        }):
            self.assertEqual(default_codex_sessions_dirs(), [
                Path("/tmp/logs/account-one"), Path("/tmp/logs/account-two"),
            ])
        with patch.dict(os.environ, {"OCX_CODEX_SESSIONS_DIRS": ""}):
            self.assertEqual(default_codex_sessions_dirs(), [])

    def test_attribute_cwd_planners_executors_and_subagents(self):
        cases = [
            (None, False, (None, None, "planner")),
            ("/", False, (None, None, "planner")),
            ("/tmp/work", False, (None, None, "planner")),
            ("/tmp/work/projects", False, (None, None, "planner")),
            ("/tmp/work/projects/subroot", False, (None, None, "planner")),
            ("/tmp/work/projects/repo-alpha/src", False, ("repo-alpha", None, "planner")),
            ("/tmp/work/projects/subroot/repo-alpha", False, ("repo-alpha", None, "planner")),
            ("/tmp/work/projects/other/repo-alpha", False, ("other", None, "planner")),
            (WORKTREE, False, ("repo-alpha", "task-001", "executor")),
            (WORKTREE + "/src", False, ("repo-alpha", "task-001", "executor")),
            ("/tmp/work/repo-alpha-worktrees/task-001/src", False,
             ("repo-alpha", "task-001", "executor")),
            (WORKTREE, True, ("repo-alpha", "task-001", "subagent")),
            ("/tmp/work/projects/repo-alpha", True, ("repo-alpha", None, "subagent")),
            (None, True, (None, None, "subagent")),
        ]
        for cwd, sidechain, expected in cases:
            with self.subTest(cwd=cwd, sidechain=sidechain):
                self.assertEqual(
                    attribute_cwd(cwd, is_sidechain=sidechain, projects_subroots=("subroot",)), expected,
                )
        # With no subroots listed, the folder under projects/ is the project.
        self.assertEqual(attribute_cwd("/tmp/work/projects/subroot/repo-alpha", projects_subroots=()),
                         ("subroot", None, "planner"))

    def test_claude_streaming_three_chunks_count_one_message(self):
        self.write_rows(self.claude / "repo-alpha" / "session-001.jsonl", [
            claude_row(output_tokens=2, thinking_tokens=1),
            claude_row(output_tokens=20, thinking_tokens=5),
            claude_row(output_tokens=12, thinking_tokens=3, timestamp="2026-12-02T12:01:00Z"),
        ])
        self.assertEqual(self.sync(), {
            "files_scanned": 1, "turns_upserted": 3, "parse_errors": 0,
        })
        self.assertEqual(len(self.turns()), 1)
        turn = self.turns()[0]
        self.assertEqual(turn["turn_key"], "claude:session-001:message-001")
        self.assertEqual(turn["output_tokens"], 20)
        self.assertEqual(turn["reasoning_tokens"], 5)
        self.assertEqual(turn["total_tokens"], 180)
        self.assertEqual(turn["ts"], "2026-12-02T12:01:00Z")
        self.assertEqual(self.sync(), ZERO_SYNC)

    def test_claude_streaming_takes_independent_component_maxima(self):
        self.write_rows(self.claude / "repo-alpha" / "stream.jsonl", [
            claude_row(input_tokens=150, cache_create=0, cache_read=90, output_tokens=1),
            claude_row(input_tokens=100, cache_create=40, cache_read=50, output_tokens=20),
        ])
        self.sync()
        turn = self.turns()[0]
        self.assertEqual(
            [turn[column] for column in (
                "input_tokens", "cache_create_tokens", "cache_read_tokens",
                "output_tokens", "total_tokens",
            )], [150, 40, 90, 20, 300],
        )

    def test_claude_sidechain_and_identity_fallbacks(self):
        request_row = claude_row(message_id=None, sidechain=True)
        request_row["session_id"] = request_row.pop("sessionId")
        request_row["requestId"] = "request-001"
        uuid_row = claude_row(message_id=None)
        uuid_row.pop("sessionId")
        uuid_row["uuid"] = "uuid-001"
        offset_row = claude_row(message_id=None)
        offset_row.pop("sessionId")
        self.write_rows(self.claude / "repo-alpha" / "fallback.jsonl", [
            request_row, uuid_row, offset_row,
        ])
        self.sync()
        turns = {turn["turn_key"]: turn for turn in self.turns()}
        self.assertEqual(len(turns), 3)
        self.assertEqual(turns["claude:session-001:request-001"]["role"], "subagent")
        self.assertIn("claude:fallback:uuid-001", turns)
        offset_key = next(key for key in turns if key.rsplit(":", 1)[1].isdigit())
        self.assertTrue(offset_key.startswith("claude:fallback:"))

    def test_claude_ignores_rows_without_assistant_usage(self):
        self.write_rows(self.claude / "repo-alpha" / "empty.jsonl", [
            {"type": "user", "message": {"usage": {"input_tokens": 99}}},
            {"type": "assistant", "message": {}},
            {"type": "assistant", "message": {"usage": None}},
        ])
        self.assertEqual(self.sync()["turns_upserted"], 0)
        self.assertEqual(self.turns(), [])

    def test_codex_fifty_cumulative_snapshots_store_only_latest(self):
        self.write_rows(self.codex / "2026" / "12" / "02" / "session-002.jsonl", [
            codex_meta(),
            {"type": "turn_context", "payload": {"model": "model-b"}},
            *[
                codex_usage(input_tokens=turn_number * 100, cached_input=turn_number * 40,
                            output_tokens=turn_number * 10)
                for turn_number in range(1, 51)
            ],
        ])
        self.assertEqual(self.sync()["turns_upserted"], 50)
        self.assertEqual(len(self.turns()), 1)
        turn = self.turns()[0]
        self.assertEqual(turn["turn_key"], "codex:session-002")
        self.assertEqual(turn["model"], "model-b")
        self.assertEqual(turn["input_tokens"], 3000)
        self.assertEqual(turn["cache_read_tokens"], 2000)
        self.assertEqual(turn["output_tokens"], 500)
        self.assertEqual(turn["total_tokens"], 5500)
        self.assertEqual(self.sync(), ZERO_SYNC)

    def test_codex_incremental_append_preserves_metadata_after_reopen(self):
        path = self.write_rows(self.codex / "imported-session.jsonl", [
            codex_meta(), {"type": "turn_context", "payload": {"model": "model-b"}},
            codex_usage(),
        ])
        self.sync()
        previous_offset = self.watermark(path)[1]
        self.connection.close()
        self.connection = sqlite3.connect(self.database)
        self.write_rows(path, [codex_usage(400, 160, 80)], append=True)
        with patch("ocx.tokens.json.loads", wraps=json.loads) as loads:
            self.assertEqual(self.sync()["turns_upserted"], 1)
        self.assertEqual(loads.call_count, 1)
        turn = self.turns()[0]
        self.assertEqual(len(self.turns()), 1)
        self.assertEqual(turn["session_id"], "session-002")
        self.assertEqual(turn["cwd"], WORKTREE)
        self.assertEqual((turn["project"], turn["task_id"], turn["role"]),
                         ("repo-alpha", "task-001", "executor"))
        self.assertEqual(turn["model"], "model-b")
        self.assertEqual(turn["total_tokens"], 480)
        self.assertGreater(self.watermark(path)[1], previous_offset)

    def test_codex_native_filename_restores_context_without_header_replay(self):
        session_id = "11111111-2222-3333-4444-555555555555"
        path = self.write_rows(
            self.codex / f"rollout-2026-12-02T12-00-00-{session_id}.jsonl",
            [codex_meta(session_id), codex_usage()],
        )
        self.sync()
        self.write_rows(path, [codex_usage(300, 100, 60)], append=True)
        with patch("ocx.tokens.json.loads", wraps=json.loads) as loads:
            self.sync()
        self.assertEqual(loads.call_count, 1)
        self.assertEqual(self.turns()[0]["cwd"], WORKTREE)
        self.assertEqual(self.turns()[0]["total_tokens"], 360)

    def test_codex_rejects_regressing_snapshots(self):
        self.write_rows(self.codex / "session-002.jsonl", [
            codex_meta(), codex_usage(400, 160, 80), codex_usage(100, 20, 10),
        ])
        self.sync()
        turn = self.turns()[0]
        self.assertEqual(turn["total_tokens"], 480)
        self.assertEqual(turn["input_tokens"], 240)
        self.assertEqual(turn["cache_read_tokens"], 160)
        self.assertEqual(turn["output_tokens"], 80)

    def test_codex_missing_metadata_uses_filename_and_ignores_last_usage(self):
        snapshot = codex_usage()
        snapshot["payload"]["info"]["last_token_usage"] = {"total_tokens": 9999}
        self.write_rows(self.codex / "session-fallback.jsonl", [
            {"type": "event_msg", "payload": {"type": "token_count", "info": None}},
            {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "last_token_usage": {"total_tokens": 9999},
            }}},
            snapshot,
        ])
        self.sync()
        turn = self.turns()[0]
        self.assertEqual(turn["turn_key"], "codex:session-fallback")
        self.assertIsNone(turn["project"])
        self.assertEqual(turn["role"], "planner")
        self.assertEqual(turn["total_tokens"], 240)

    def test_codex_missing_total_uses_components_without_cached_double_count(self):
        snapshot = codex_usage(200, 80, 40, cache_write=10, total_tokens=0, reasoning=15)
        self.write_rows(self.codex / "session-002.jsonl", [codex_meta(), snapshot])
        self.sync()
        turn = self.turns()[0]
        self.assertEqual(turn["input_tokens"], 120)
        self.assertEqual(turn["cache_create_tokens"], 10)
        self.assertEqual(turn["reasoning_tokens"], 15)
        self.assertEqual(turn["total_tokens"], 250)

    def test_codex_metadata_only_sync_preserves_model_for_later_usage(self):
        path = self.write_rows(self.codex / "imported.jsonl", [
            codex_meta(), {"type": "turn_context", "payload": {"model": "model-b"}},
        ])
        self.sync()
        self.write_rows(path, [codex_usage()], append=True)
        self.sync()
        self.assertEqual(self.turns()[0]["model"], "model-b")
        self.assertEqual(self.turns()[0]["cwd"], WORKTREE)

    def test_codex_context_change_without_snapshot_is_preserved(self):
        path = self.write_rows(self.codex / "session-002.jsonl", [
            codex_meta(), codex_usage(),
        ])
        self.sync()
        self.write_rows(path, [
            {"type": "turn_context", "payload": {"model": "model-c"}},
        ], append=True)
        self.sync()
        self.write_rows(path, [codex_usage(300, 100, 60)], append=True)
        self.sync()
        self.assertEqual(self.turns()[0]["model"], "model-c")

    def test_incremental_append_parses_only_new_bytes(self):
        path = self.write_rows(self.claude / "repo-alpha" / "session-001.jsonl", [claude_row()])
        self.sync()
        previous_offset = self.watermark(path)[1]
        with patch("ocx.tokens.json.loads", side_effect=AssertionError("replayed bytes")):
            self.assertEqual(self.sync(), ZERO_SYNC)
        self.write_rows(path, [claude_row("message-002")], append=True)
        with patch("ocx.tokens.json.loads", wraps=json.loads) as loads:
            self.assertEqual(self.sync()["turns_upserted"], 1)
            self.assertEqual(loads.call_count, 1)
        self.assertGreater(self.watermark(path)[1], previous_offset)
        self.assertEqual(len(self.turns()), 2)

    def test_partial_line_waits_for_newline_including_split_utf8(self):
        path = self.write_rows(self.claude / "repo-alpha" / "session-001.jsonl", [claude_row()])
        self.sync()
        previous_offset = self.watermark(path)[1]
        partial = (json.dumps(claude_row("message-café"), ensure_ascii=False) + "\n").encode()
        split_at = partial.index("é".encode()) + 1
        with path.open("ab") as stream:
            stream.write(partial[:split_at])
        self.assertEqual(self.sync()["parse_errors"], 0)
        self.assertEqual(self.watermark(path)[1], previous_offset)
        with path.open("ab") as stream:
            stream.write(partial[split_at:-1])
        self.assertEqual(self.sync()["turns_upserted"], 0)
        self.assertEqual(self.watermark(path)[1], previous_offset)
        with path.open("ab") as stream:
            stream.write(b"\n")
        self.assertEqual(self.sync()["turns_upserted"], 1)
        self.assertEqual(self.watermark(path)[1], path.stat().st_size)
        self.assertEqual(len(self.turns()), 2)

    def test_truncation_resets_offset_and_keeps_existing_turns(self):
        path = self.write_rows(self.claude / "repo-alpha" / "session-001.jsonl", [
            claude_row(), claude_row("message-002"),
        ])
        self.sync()
        previous_inode, previous_offset = self.watermark(path)
        self.write_rows(path, [claude_row("message-003")])
        self.assertLess(path.stat().st_size, previous_offset)
        self.assertEqual(path.stat().st_ino, previous_inode)
        self.assertEqual(self.sync()["turns_upserted"], 1)
        self.assertEqual(self.watermark(path)[1], path.stat().st_size)
        self.assertEqual(len(self.turns()), 3)

    def test_inode_rotation_resets_offset_without_duplicate_turns(self):
        path = self.write_rows(self.claude / "repo-alpha" / "session-001.jsonl", [claude_row()])
        self.sync()
        previous_inode = self.watermark(path)[0]
        path.rename(path.with_suffix(".old"))
        self.write_rows(path, [claude_row(), claude_row("message-002")])
        self.assertNotEqual(path.stat().st_ino, previous_inode)
        self.sync()
        self.assertEqual(len(self.turns()), 2)
        self.assertEqual(self.watermark(path)[1], path.stat().st_size)
        self.assertEqual(self.sync(), ZERO_SYNC)

    def test_corrupt_lines_count_once_and_valid_rows_continue(self):
        path = self.claude / "corrupt.jsonl"
        malformed_usage = claude_row("invalid")
        malformed_usage["message"]["usage"]["input_tokens"] = "invalid"
        path.write_bytes(
            b"not json\n\xff\n[]\n"
            + (json.dumps(malformed_usage) + "\n\n \t\r\n").encode()
            + (json.dumps(claude_row()) + "\r\n").encode()
        )
        result = self.sync()
        self.assertEqual(result["parse_errors"], 4)
        self.assertEqual(result["turns_upserted"], 1)
        self.assertEqual(self.watermark(path)[1], path.stat().st_size)
        self.assertEqual(self.sync(), ZERO_SYNC)

    def test_old_untracked_files_are_skipped_but_watermarked_files_continue(self):
        tracked = self.write_rows(self.claude / "tracked.jsonl", [claude_row()])
        self.sync()
        old_untracked = self.write_rows(self.claude / "old.jsonl", [claude_row("message-old")])
        self.write_rows(tracked, [claude_row("message-new")], append=True)
        ancient = datetime.now(timezone.utc).timestamp() - 90 * 86400
        os.utime(tracked, (ancient, ancient))
        os.utime(old_untracked, (ancient, ancient))
        result = self.sync()
        self.assertEqual(result["files_scanned"], 1)
        self.assertEqual(len(self.turns()), 2)
        self.assertIsNone(self.watermark(old_untracked))
        self.assertEqual(self.sync(max_age_days=None)["turns_upserted"], 1)
        self.assertEqual(len(self.turns()), 3)

    def test_recursive_logs_and_overlapping_roots_scan_each_file_once(self):
        self.write_rows(
            self.claude / "repo-alpha" / "subagents" / "deep.jsonl",
            [claude_row(sidechain=True)],
        )
        self.write_rows(self.codex / "2026" / "session-002.jsonl", [codex_meta(), codex_usage()])
        result = sync_token_logs(
            self.connection, claude_projects_dir=self.claude,
            codex_sessions_dirs=[self.codex, self.codex / "2026", self.codex],
            gemini_dirs=(),
        )
        self.assertEqual(result["files_scanned"], 2)
        self.assertEqual(result["turns_upserted"], 2)
        self.assertEqual(len(self.turns()), 2)

    def test_missing_directories_are_empty(self):
        self.assertEqual(sync_token_logs(
            self.connection, claude_projects_dir=self.root / "missing-claude",
            codex_sessions_dirs=[self.root / "missing-codex"],
            gemini_dirs=(),
        ), ZERO_SYNC)

    def test_transaction_rolls_back_usage_and_watermark_on_database_failure(self):
        path = self.write_rows(self.claude / "session-001.jsonl", [claude_row()])
        self.connection.executescript(
            "CREATE TRIGGER reject_watermark BEFORE INSERT ON token_watermarks "
            "BEGIN SELECT RAISE(ABORT, 'test failure'); END;"
        )
        with self.assertRaises(sqlite3.IntegrityError):
            self.sync()
        self.assertEqual(self.turns(), [])
        self.assertIsNone(self.watermark(path))
        self.assertEqual(self.connection.execute(
            "SELECT COUNT(*) FROM token_file_contexts"
        ).fetchone()[0], 0)

    def test_today_telemetry_sums_savings_separately_and_includes_cache_creation(self):
        self.write_rows(self.claude / "telemetry.jsonl", [
            claude_row(),
            claude_row("message-002", cwd="/tmp/work/projects/repo-beta"),
            claude_row("message-old", timestamp="2026-12-01T12:00:00Z"),
        ])
        self.sync()
        self.add_shunt(70)
        self.add_shunt(30, project="repo-beta")
        self.add_shunt(900, timestamp="2026-12-01T12:00:00Z")
        self.assertEqual(get_today_telemetry(
            self.connection, today_prefix="2026-12-02",
        ), TokenSummary(
            today_total_tokens=360, today_input_tokens=200,
            today_cache_read_tokens=100, today_output_tokens=40,
            cache_hit_ratio=0.3125, shunt_tokens_saved=100, freshness_status="never_synced",
        ))

    def test_today_telemetry_defaults_to_current_utc_date(self):
        timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d") + "T00:00:00Z"
        self.write_rows(self.claude / "today.jsonl", [claude_row(timestamp=timestamp)])
        self.sync()
        self.assertEqual(get_today_telemetry(self.connection).today_total_tokens, 180)

    def test_empty_queries_have_zero_totals_and_zero_cache_ratio(self):
        self.assertEqual(get_today_telemetry(self.connection), TokenSummary(freshness_status="never_synced"))
        report = get_token_report(self.connection)
        self.assertEqual(report["totals"]["total_tokens"], 0)
        self.assertEqual(report["totals"]["cache_hit_ratio"], 0.0)
        self.assertEqual(report["totals"]["shunt_tokens_saved"], 0)
        for group in ("by_harness", "by_role", "by_model", "by_project", "top_tasks"):
            self.assertEqual(report[group], [])

    def test_report_totals_groups_and_since_project_filters(self):
        self.write_rows(self.claude / "report.jsonl", [
            claude_row(),
            claude_row("message-beta", cwd="/tmp/work/projects/repo-beta",
                       model="model-c", sidechain=True),
            claude_row("message-old", timestamp="2026-12-01T12:00:00Z"),
        ])
        self.write_rows(self.codex / "session-002.jsonl", [
            codex_meta(cwd="/tmp/work/projects/repo-alpha"),
            {"type": "turn_context", "payload": {"model": "model-b"}},
            codex_usage(),
        ])
        self.sync()
        self.add_shunt(70)
        self.add_shunt(30, project="repo-beta")
        self.add_shunt(900, timestamp="2026-12-01T12:00:00Z")
        report = get_token_report(self.connection, since="2026-12-02", project="repo-alpha")
        self.assertEqual(report["totals"], {
            "total_tokens": 420, "input_tokens": 220, "cache_create_tokens": 10,
            "cache_read_tokens": 130, "output_tokens": 60, "reasoning_tokens": 15,
            "cache_hit_ratio": 0.3611, "shunt_tokens_saved": 70,
        })
        self.assertEqual(
            {group["harness"]: group["total_tokens"] for group in report["by_harness"]},
            {"claude": 180, "codex": 240},
        )
        self.assertEqual({group["role"] for group in report["by_role"]}, {"planner", "executor"})
        self.assertEqual({group["model"] for group in report["by_model"]}, {"model-a", "model-b"})
        self.assertEqual([group["project"] for group in report["by_project"]], ["repo-alpha"])
        self.assertEqual(len(report["top_tasks"]), 1)
        self.assertEqual(report["top_tasks"][0]["task_id"], "task-001")
        self.assertEqual(report["top_tasks"][0]["total_tokens"], 180)
        self.assertEqual(get_token_report(self.connection)["totals"]["total_tokens"], 780)
        self.assertEqual(get_token_report(
            self.connection, since="2026-12-02",
        )["totals"]["total_tokens"], 600)
        self.assertEqual(get_token_report(
            self.connection, project="repo-alpha",
        )["totals"]["total_tokens"], 600)
        self.assertEqual(get_token_report(
            self.connection, project="repo-alpha' OR 1=1 --",
        )["totals"]["total_tokens"], 0)

    def test_report_limits_projects_and_tasks_and_groups_by_project_task_pair(self):
        rows = []
        for project_number in range(20):
            rows.append(claude_row(
                f"message-{project_number:03d}",
                cwd=f"/tmp/work/projects/repo-{project_number:03d}/.claude/worktrees/task-001",
                output_tokens=project_number,
            ))
        self.write_rows(self.claude / "ranked.jsonl", rows)
        self.sync()
        report = get_token_report(self.connection)
        self.assertEqual(len(report["by_project"]), 15)
        self.assertEqual(len(report["top_tasks"]), 10)
        self.assertEqual(report["by_project"][0]["project"], "repo-019")
        self.assertEqual(report["top_tasks"][0]["project"], "repo-019")
        self.assertEqual(report["top_tasks"][-1]["project"], "repo-010")
        totals = [group["total_tokens"] for group in report["top_tasks"]]
        self.assertEqual(totals, sorted(totals, reverse=True))


class TelemetryV2Tests(unittest.TestCase):
    setUp = TokenTests.setUp
    write_rows = TokenTests.write_rows

    def test_weighted_costs(self):
        from ocx.tokens import estimate_weighted_cost_usd
        for family in ("opus", "fable", "sonnet", "haiku", "gpt", "o3", "o4", "codex", "gemini", "unknown", None):
            with self.subTest(family=family):
                full = estimate_weighted_cost_usd(family, input_tokens=1_000_000)
                self.assertGreater(full, 0)
                self.assertAlmostEqual(estimate_weighted_cost_usd(family, cache_read_tokens=1_000_000), full * .1)
                self.assertAlmostEqual(estimate_weighted_cost_usd(family, cache_create_tokens=1_000_000), full * 1.25)
                self.assertEqual(estimate_weighted_cost_usd(family, input_tokens=-5, cache_read_tokens=-5, cache_create_tokens=-5, output_tokens=-5), 0)
                self.assertGreater(estimate_weighted_cost_usd(family, output_tokens=1_000_000), full)
        self.assertEqual(estimate_weighted_cost_usd("sonnet", input_tokens=1_000_000, cache_read_tokens=1_000_000, cache_create_tokens=1_000_000, output_tokens=1_000_000), 22.05)

    def test_classify_tool_names(self):
        from ocx.tokens import classify_tool_name
        groups = {"read": ["Read", "read_file", "view_file"], "edit": ["Edit", "Write", "apply_patch", "edit_file"],
                  "search": ["Grep", "Glob", "find_by_name"], "subagent": ["Agent", "invoke_subagent"],
                  "wait_poll": ["Monitor", "sleep", "schedule"], "shell_test": ["Bash", "run_command", "shell"], "other": ["unknown"]}
        for expected, names in groups.items():
            for name in names:
                self.assertEqual(classify_tool_name(name), expected)
        self.assertEqual(classify_tool_name("functions.exec_command"), "shell_test")

    def test_native_tool_extraction_and_replay(self):
        row = claude_row()
        row["message"]["content"] = [{"type": "tool_use", "id": "a", "name": "Read", "input": {}}]
        result = {"type": "user", "sessionId": "session-001", "message": {"content": [{"type": "tool_result", "tool_use_id": "a", "content": "héllo", "duration_ms": 5}]}}
        self.write_rows(self.claude / "a.jsonl", [row, result, row])
        self.write_rows(self.codex / "b.jsonl", [codex_meta(),
            {"type": "response_item", "payload": {"type": "function_call", "call_id": "b", "name": "exec_command", "arguments": "{}"}},
            {"type": "response_item", "payload": {"type": "function_call_output", "call_id": "b", "output": "ok"}},
            {"type": "response_item", "payload": {"type": "function_call", "name": 42}},
            {"type": "assistant", "message": {"content": None}}])
        args = dict(claude_projects_dir=self.claude, codex_sessions_dirs=[self.codex], gemini_dirs=[])
        sync_token_logs(self.connection, **args)
        sync_token_logs(self.connection, **args)
        rows = self.connection.execute("SELECT tool_class, output_bytes, duration_ms, project, task_id FROM tool_telemetry ORDER BY harness").fetchall()
        self.assertEqual(rows, [("read", 6, 5, "repo-alpha", "task-001"), ("shell_test", 2, 0, "repo-alpha", "task-001")])


if __name__ == "__main__":
    unittest.main()
