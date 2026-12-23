"""Zero-click telemetry across real CLI, Git worktrees, SQLite, and native logs."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ocx import cli
from ocx.critic import run_critic_review
from ocx.state_machine import TaskStateMachine


def blocker(path="module.py", title="Handle missing input"):
    return {"category": "correctness", "file_path": path, "line_number": 1,
            "title": title, "detail": "The input raises an exception.", "suggested_fix": "Check the input."}


class TelemetryV2E2ETests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "projects" / "sample"
        self.repo.mkdir(parents=True)
        self.git(self.repo, "init", "-b", "main")
        self.git(self.repo, "config", "user.name", "Test Author")
        self.git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "module.py").write_text("value = 0\n")
        (self.repo / "README.md").write_text("Example project\n")
        (self.repo / ".gitignore").write_text(".claude/\n")
        self.commit(self.repo, "initial")
        self.db, self.state = self.root / "tasks.db", self.root / "state.json"
        self.config = self.root / "config.json"
        self.config.write_text("{}")
        self.claude, self.codex = self.root / "claude", self.root / "codex"
        self.claude.mkdir()
        self.codex.mkdir()
        env = patch.dict(os.environ, {
            "OCX_DB_PATH": str(self.db), "OCX_STATE_PATH": str(self.state),
            "OCX_CONFIG_PATH": str(self.config), "OCX_MODELS_PATH": str(self.root / "models.toml"),
            "OCX_ACTIVE_OVERRIDE_PATH": str(self.root / "override.json"),
            "PITLOOP_PROFILES_PATH": str(self.root / "profiles.toml"), "PITLOOP_PROFILE": "",
            "OCX_CLAUDE_PROJECTS_DIR": str(self.claude), "OCX_CODEX_SESSIONS_DIRS": str(self.codex),
            "OCX_GEMINI_DIRS": "", "OCX_DISABLE_AUTO_SYNC": "0", "PITLOOP_AUTO_MW": "0",
            "OCX_DIAGNOSTICS_PATH": str(self.root / "diagnostics.jsonl"),
        })
        env.start()
        self.addCleanup(env.stop)
        self.responses, self.calls = [], []
        critic = patch("ocx.cli.run_critic_review", side_effect=self.critic)
        critic.start()
        self.addCleanup(critic.stop)
        agents = patch("ocx.cli.list_herdr_agents", return_value=[])
        agents.start()
        self.addCleanup(agents.stop)

    def git(self, repo, *args):
        return subprocess.run(["git", "-C", str(repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def commit(self, repo, message, *, future=False):
        self.git(repo, "add", ".")
        env = dict(os.environ)
        if future:
            timestamp = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
            env.update(GIT_AUTHOR_DATE=timestamp, GIT_COMMITTER_DATE=timestamp)
        subprocess.run(["git", "-C", str(repo), "commit", "-qm", message],
                       check=True, capture_output=True, env=env)
        return self.git(repo, "rev-parse", "HEAD")

    def machine(self):
        return TaskStateMachine(self.db, self.state)

    def rows(self, sql, parameters=()):
        with self.machine() as machine:
            return [dict(row) for row in machine.connection.execute(sql, parameters)]

    def invoke(self, *args, expected=0, text=False):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = cli.main([*args, *([] if text else ["--json"])], prog="pitloop")
        if expected is not None:
            self.assertEqual(code, expected, stderr.getvalue() or stdout.getvalue())
        return stdout.getvalue() if text else json.loads(stdout.getvalue())

    def cut(self, task_id):
        worktree = self.repo / ".claude" / "worktrees" / task_id
        self.invoke("cut", task_id, "--repo", str(self.repo), "--worktree", str(worktree),
                    "--goal", "Handle input", "--base", "main", "--executor", "claude",
                    "--tier", "2", "--acceptance", "true", "--allow", "module.py", "--allow", "evidence/")
        with self.machine() as machine:
            machine.transition_task("sample", task_id, "running", source="test")
        return worktree

    def critic(self, task, **kwargs):
        self.calls.append(kwargs)
        # CLI review is strict by default: the stub critic reports covering the whole diff.
        response = {"reviewed_files": list(kwargs.get("changed_files") or []), **self.responses.pop(0)}
        def runner(command, **options):
            return subprocess.CompletedProcess(command, 0, json.dumps(response), "")
        return run_critic_review(task, runner=runner, load_base_rules=False, **kwargs)

    def review(self, task_id, *findings):
        self.responses.append({"verdict": "changes_requested" if findings else "approve",
                               "summary": "Checked input", "blockers": list(findings), "notes": []})
        self.invoke("verify", task_id)  # Stage 1 must exit 0 on current HEAD
        return self.invoke("review", task_id, expected=1 if findings else 0)

    def logs(self, worktree):
        timestamp = datetime.now(timezone.utc).isoformat()
        assistant = {
            "type": "assistant", "sessionId": "claude-session", "cwd": str(worktree), "timestamp": timestamp,
            "message": {"id": "message-1", "model": "claude-sonnet",
                        "usage": {"input_tokens": 100, "cache_creation_input_tokens": 10,
                                  "cache_read_input_tokens": 50, "output_tokens": 20},
                        "content": [{"type": "tool_use", "id": "read-1", "name": "Read", "input": {}}]},
        }
        result = {"type": "user", "sessionId": "claude-session", "timestamp": timestamp,
                  "message": {"content": [{"type": "tool_result", "tool_use_id": "read-1", "content": "hello"}]}}
        codex = [
            {"type": "session_meta", "payload": {"id": "codex-session", "cwd": str(worktree), "timestamp": timestamp}},
            {"type": "event_msg", "timestamp": timestamp, "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 200, "cached_input_tokens": 80, "output_tokens": 40, "total_tokens": 240}}}},
            {"type": "response_item", "timestamp": timestamp, "payload": {
                "type": "function_call", "call_id": "shell-1", "name": "exec_command", "arguments": "{}"}},
            {"type": "response_item", "timestamp": timestamp, "payload": {
                "type": "function_call_output", "call_id": "shell-1", "output": "ok"}},
        ]
        for path, rows in ((self.claude / "session.jsonl", [assistant, result]), (self.codex / "session.jsonl", codex)):
            path.write_text("".join(json.dumps(row) + "\n" for row in rows))

    def merge_and_clean(self, task_id, *, sweep=True):
        self.git(self.repo, "merge", "--ff-only", f"pitloop/{task_id}")
        return self.invoke("clean", "--merged") if sweep else self.invoke("clean", task_id)

    def test_complete_zero_click_pipeline(self):
        worktree = self.cut("fold")
        (worktree / "module.py").write_text("value = 1\n")
        (worktree / "evidence").mkdir()
        (worktree / "evidence" / "result.md").write_text("Snapshot\n")
        first_head = self.commit(worktree, "introduce input bug")
        self.invoke("verify", "fold")
        self.review("fold", blocker(), blocker("evidence/result.md"))
        review = self.rows("SELECT * FROM critic_reviews")[0]
        self.assertEqual((review["product_files"], review["excluded_files"], review["review_mode"], review["downgraded_count"]), (1, 1, "full", 1))
        self.assertEqual(review["diff_chars"], len(self.calls[0]["diff_text"]))
        self.assertGreater(review["diff_chars"], 0)
        self.assertEqual({r["disposition"] for r in self.rows("SELECT disposition FROM critic_findings")}, {"noise_excluded", "pending"})
        (worktree / "module.py").write_text("value = 2\n")
        self.commit(worktree, "fold input fix")
        self.invoke("verify", "fold")
        self.review("fold", blocker(title="Fold introduced another edge case"))
        self.assertEqual(self.calls[-1]["prior_head_sha"], first_head)
        self.assertEqual(self.rows("SELECT review_mode FROM critic_reviews WHERE round_num=2")[0]["review_mode"], "delta")
        self.assertEqual(self.rows("SELECT disposition FROM critic_findings WHERE round_num=2")[0]["disposition"], "pending")
        self.logs(worktree)
        stale = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
        with self.machine() as machine:
            machine.connection.execute(
                "INSERT INTO lessons (repo,category,fingerprint,summary,status,created_at,updated_at) VALUES ('sample','runtime','idle','Unused lesson','approved',?,?)",
                (stale, stale))
            machine.connection.commit()
        cleaned = self.merge_and_clean("fold")
        self.assertEqual(len(cleaned["cleaned"]), 1)
        self.assertEqual(self.rows("SELECT state FROM tasks WHERE task_id='fold'")[0]["state"], "archived")
        self.assertFalse(worktree.exists())
        self.assertEqual(self.rows("SELECT disposition FROM critic_findings WHERE round_num=1 AND severity='blocker'")[0]["disposition"], "fixed_product_bug")
        self.assertEqual(self.rows("SELECT status FROM lessons")[0]["status"], "retired")
        self.assertEqual(self.rows("SELECT SUM(total_tokens) AS n FROM token_turns")[0]["n"], 420)
        self.assertEqual(self.rows("SELECT SUM(call_count) AS n FROM tool_telemetry")[0]["n"], 2)
        self.assertEqual(len(self.rows("SELECT * FROM token_watermarks")), 2)

        accepted_tree = self.cut("accepted")
        (accepted_tree / "module.py").write_text("value = 3\n")
        self.commit(accepted_tree, "another input change")
        self.invoke("verify", "accepted")
        self.review("accepted", blocker())
        self.invoke("accept", "accepted", "--reason", "verified named checks")
        finding = self.rows("SELECT * FROM critic_findings WHERE task_id='accepted'")[0]
        self.assertEqual((finding["disposition"], finding["disposition_source"]), ("trivial_accepted", "accept_bypass"))
        self.merge_and_clean("accepted")
        self.assertEqual(self.rows("SELECT SUM(total_tokens) AS n FROM token_turns")[0]["n"], 420)
        self.assertEqual(self.rows("SELECT SUM(call_count) AS n FROM tool_telemetry")[0]["n"], 2)
        (self.repo / "module.py").write_text("value = 4\n")
        self.commit(self.repo, "fix: input guard", future=True)
        payload = self.invoke("insights", "--since", "30d", "--project", "sample", "--prune", "--no-sync",
                              "--scan-regressions", str(self.repo))
        self.assertEqual(self.rows("SELECT disposition FROM critic_findings WHERE task_id='accepted'")[0]["disposition"], "missed_real_defect")
        report = payload["report"]
        self.assertEqual(report["time_and_friction"]["tasks_total"], 2)
        self.assertEqual(report["time_and_friction"]["tasks_final_merged"], 2)
        self.assertEqual(report["tokens_and_cost"]["total_tokens"], 420)
        self.assertGreater(report["tokens_and_cost"]["weighted_cost_usd"], 0)
        self.assertAlmostEqual(report["tokens_and_cost"]["cache_hit_ratio"], 130 / 360, places=4)
        self.assertEqual({key: bucket["calls"] for key, bucket in report["tokens_and_cost"]["tool_buckets"].items()},
                         {"read": 1, "shell_test": 1})
        self.assertEqual(set(report["tokens_and_cost"]["by_harness"]), {"claude", "codex"})
        self.assertEqual(report["review_health"]["total_reviews"], 3)
        self.assertEqual(report["review_health"]["fold_induced_churn"], 0)
        self.assertEqual(report["review_health"]["missed_real_defect"], 2)
        self.assertEqual(report["review_health"]["resolution_rate"], 0.3333)
        self.assertEqual(report["review_health"]["false_block_rate"], 0.0)
        self.assertIsInstance(report["recommendations"], list)
        self.assertEqual(report["bloat_audit"]["active_lessons_by_repo"], {})
        self.assertEqual(report["bloat_audit"]["stale_lesson_candidates"], [])
        self.assertIn("maintenance", payload)
        text = self.invoke("insights", "--since", "30d", "--prune", "--no-sync", text=True)
        for section in ("Time & friction", "Tokens & cost", "Review health", "Recommendations", "Bloat & cleanup audit"):
            self.assertIn(section, text)

        # Append a producer turn after cleanup; only unread bytes should import.
        path = self.claude / "session.jsonl"
        appended = json.loads(path.read_text().splitlines()[0])
        appended["message"]["id"] = "message-2"
        appended["message"]["content"][0]["id"] = "read-2"
        with path.open("a") as stream:
            stream.write(json.dumps(appended) + "\n")
        incremental = self.invoke("insights", "--since", "30d", "--project", "sample")["report"]
        self.assertEqual(incremental["tokens_and_cost"]["total_tokens"], 600)
        self.assertEqual(incremental["tokens_and_cost"]["tool_buckets"]["read"]["calls"], 2)
        repeated = self.invoke("insights", "--since", "30d", "--project", "sample")["report"]
        self.assertEqual(repeated["tokens_and_cost"], incremental["tokens_and_cost"])

    def test_clean_previews_do_not_attribute_or_sync(self):
        worktree = self.cut("preview")
        (worktree / "module.py").write_text("value = 1\n")
        self.commit(worktree, "input change")
        self.review("preview", blocker())
        self.git(self.repo, "merge", "--ff-only", "pitloop/preview")
        with patch("ocx.cli.attribute_task_merge") as attribute, \
             patch("ocx.cli.sync_token_logs") as sync, \
             patch("ocx.cli.auto_maintain_lessons") as maintain:
            self.invoke("clean", "preview", "--dry-run")
            self.invoke("clean", "--merged", "--dry-run")
        attribute.assert_not_called()
        sync.assert_not_called()
        maintain.assert_not_called()
        self.assertTrue(worktree.exists())
        self.assertEqual(self.rows("SELECT disposition FROM critic_findings")[0]["disposition"], "pending")

    def test_lifecycle_attribution_and_maintenance_fail_open(self):
        worktree = self.cut("fail-open")
        (worktree / "module.py").write_text("value = 1\n")
        self.commit(worktree, "input change")
        self.invoke("verify", "fail-open")
        self.review("fail-open", blocker())
        (worktree / "module.py").write_text("value = 2\n")
        self.commit(worktree, "fold change")
        with patch("ocx.cli.attribute_fold_churn", side_effect=RuntimeError("diff failed")):
            self.review("fail-open", blocker())
        self.invoke("verify", "fail-open")
        with patch("ocx.cli.attribute_task_merge", side_effect=RuntimeError("diff failed")):
            self.invoke("accept", "fail-open", "--reason", "verified named checks")
        with patch("ocx.cli.attribute_task_merge", side_effect=RuntimeError("diff failed")), \
             patch("ocx.cli.sync_token_logs", side_effect=OSError("logs unavailable")), \
             patch("ocx.cli.auto_maintain_lessons", side_effect=RuntimeError("maintenance failed")):
            self.merge_and_clean("fail-open", sweep=False)
        self.assertFalse(worktree.exists())
        diagnostics = [json.loads(line) for line in (self.root / "diagnostics.jsonl").read_text().splitlines()]
        self.assertEqual([row["command"] for row in diagnostics], ["review", "accept", "clean", "clean", "clean"])


if __name__ == "__main__":
    unittest.main()
