"""Two-sided tests for pure OCX log parsers."""

from dataclasses import FrozenInstanceError
import hashlib
import unittest

from ocx.parsers import (
    compute_line_hash,
    decode_hex_field,
    parse_cut_line,
    parse_dispatch_line,
    parse_kv_tokens,
    parse_launch_line,
    parse_review_line,
)
from ocx.schema import CutEvent, DispatchEvent, LaunchEvent, ReviewEvent

TIMESTAMP = "2026-12-01T14:34:45-0700"
WORKTREE = "/tmp/repos/repo-alpha/.claude/worktrees/task-001"


class FieldTests(unittest.TestCase):
    def test_line_hash_is_exact_stable_sha256(self):
        expected = hashlib.sha256(b"ocx.log\nexample").hexdigest()
        self.assertEqual(compute_line_hash("ocx.log", "example"), expected)
        self.assertEqual(compute_line_hash("ocx.log", "example"), expected)
        self.assertNotEqual(compute_line_hash("ocx-review.log", "example"), expected)
        self.assertNotEqual(compute_line_hash("ocx.log", "example "), expected)

    def test_hex_decodes_utf8_and_empty_text(self):
        for text in ("", "repo-alpha", WORKTREE, "repo-café/日本語"):
            with self.subTest(text=text):
                self.assertEqual(decode_hex_field(text.encode("utf-8").hex()), text)

    def test_hex_rejects_invalid_hex_and_utf8(self):
        for raw in ("z1", "123", "0x61", "ff", "c328", "e282"):
            with self.subTest(raw=raw):
                self.assertIsNone(decode_hex_field(raw))

    def test_tokens_preserve_brackets_equals_and_empty_values(self):
        self.assertEqual(
            parse_kv_tokens(
                "bare runtime=[claude-code] note=[two words] token=left=right "
                "empty= =bad project=old project=repo-alpha"
            ),
            {
                "runtime": "[claude-code]", "note": "[two words]",
                "token": "left=right", "empty": "", "project": "repo-alpha",
            },
        )

    def test_tokens_ignore_blank_and_bare_input(self):
        for text in ("", "  \t", "bare another-bare =invalid"):
            with self.subTest(text=text):
                self.assertEqual(parse_kv_tokens(text), {})


class LaunchParserTests(unittest.TestCase):
    def test_complete_launch_matches_frozen_schema(self):
        line = (
            f"{TIMESTAMP} project=repo-alpha id=task-001 executor=sonnet "
            "model=claude-sonnet-5-5 base_main=d4080df5 runtime=[claude-code] dryrun=0"
        )
        parsed = parse_launch_line(line)
        self.assertEqual(
            parsed,
            LaunchEvent(
                compute_line_hash("ocx.log", line), TIMESTAMP, "repo-alpha",
                "task-001", "sonnet", "claude-sonnet-5-5", "d4080df5",
                "claude-code", False,
            ),
        )
        with self.assertRaises(FrozenInstanceError):
            parsed.project = "changed"

    def test_dryrun_is_true_only_for_one(self):
        base = f"{TIMESTAMP} project=repo-alpha id=task-001 executor=gpt model=model-a"
        for suffix, expected in (("", False), (" dryrun=0", False),
                                 (" dryrun=1", True), (" dryrun=true", False)):
            with self.subTest(suffix=suffix):
                self.assertIs(parse_launch_line(base + suffix).dryrun, expected)

    def test_runtime_is_optional_or_unbracketed(self):
        base = f"{TIMESTAMP} project=repo-alpha id=task-001 executor=gpt model=model-a"
        self.assertIsNone(parse_launch_line(base).runtime)
        self.assertEqual(parse_launch_line(base + " runtime=codex").runtime, "codex")

    def test_corrupt_and_truncated_launches_are_rejected(self):
        for line in (
            "", " \t", "garbage", f"{TIMESTAMP} project=repo-alpha",
            f"{TIMESTAMP} project=repo-alpha id=task-001 executor=gpt",
            f"{TIMESTAMP} project= id=task-001 executor=gpt model=model-a",
            "2026-02-30T12:00:00Z project=repo-alpha id=task-001 executor=gpt model=a",
            "bad-time project=repo-alpha id=task-001 executor=gpt model=a",
            f"{TIMESTAMP} project=repo-alpha id=task-001 executor=gpt model=a runtime=[cut",
        ):
            with self.subTest(line=line):
                self.assertIsNone(parse_launch_line(line))


class DispatchParserTests(unittest.TestCase):
    def test_start_maps_all_fields_and_prefers_execution_epoch(self):
        line = (
            f"{TIMESTAMP} event=start run_id=run-001 role=executor project=repo-alpha "
            f"id=task-001 lane=sonnet wt={WORKTREE} t_invoke=1796160885.23 "
            "t_exec=1796160885.55 risk=medium tier=2"
        )
        self.assertEqual(
            parse_dispatch_line(line),
            DispatchEvent(
                compute_line_hash("ocx-dispatch.log", line), TIMESTAMP, "start",
                "run-001", "executor", "repo-alpha", "task-001", "sonnet",
                WORKTREE, 2, "medium", None, 1796160885.55,
            ),
        )

    def test_start_falls_back_to_invocation_epoch(self):
        base = f"{TIMESTAMP} event=start run_id=run-001 t_invoke=123.5"
        self.assertEqual(parse_dispatch_line(base).epoch_sec, 123.5)
        self.assertEqual(parse_dispatch_line(base + " t_exec=invalid").epoch_sec, 123.5)
        self.assertEqual(parse_dispatch_line(base + " t_exec=0").epoch_sec, 0.0)

    def test_optional_start_values_remain_none(self):
        parsed = parse_dispatch_line(f"{TIMESTAMP} event=start run_id=run-001 tier=bad")
        self.assertIsNone(parsed.tier)
        self.assertIsNone(parsed.epoch_sec)
        self.assertIsNone(parsed.project)

    def test_exit_maps_code_and_end_epoch_without_task_identity(self):
        line = f"{TIMESTAMP} event=exit run_id=run-001 exit=-9 t_end=1796160904.61"
        self.assertEqual(
            parse_dispatch_line(line),
            DispatchEvent(
                compute_line_hash("ocx-dispatch.log", line), TIMESTAMP, "exit",
                "run-001", exit_code=-9, epoch_sec=1796160904.61,
            ),
        )

    def test_bad_optional_tier_does_not_discard_start(self):
        for tier in ("two", "2.5", str(2**64)):
            with self.subTest(tier=tier):
                self.assertIsNone(parse_dispatch_line(
                    f"{TIMESTAMP} event=start run_id=run-001 tier={tier}"
                ).tier)

    def test_corrupt_and_truncated_dispatches_are_rejected(self):
        for line in (
            "", " ", f"{TIMESTAMP}", f"{TIMESTAMP} event=start",
            f"{TIMESTAMP} event=unknown run_id=run-001",
            f"{TIMESTAMP} event=exit run_id=run-001",
            f"{TIMESTAMP} event=exit run_id=run-001 exit=bad",
            f"{TIMESTAMP} event=exit run_id=run-001 exit={2**64}",
            f"{TIMESTAMP} event=exit run_id=run-001 exit=0 t_end=nan",
            f"{TIMESTAMP} event=exit run_id=run-001 exit=0 t_end=1e999",
            f"{TIMESTAMP} event=start run_id=run-001 t_exec=inf",
            f"{TIMESTAMP} event=start run_id=run-001 t_invoke=broken",
            "2026-99-01T12:00:00Z event=start run_id=run-001",
        ):
            with self.subTest(line=line):
                self.assertIsNone(parse_dispatch_line(line))


class ReviewParserTests(unittest.TestCase):
    def test_launch_defaults_event_and_maps_fields(self):
        line = (
            f"{TIMESTAMP} project=repo-alpha id=task-001 reviewer=gpt "
            "account=personal model=gpt-6.1-sol effort=high base=5f057638"
        )
        self.assertEqual(
            parse_review_line(line),
            ReviewEvent(
                compute_line_hash("ocx-review.log", line), TIMESTAMP, "launch",
                "repo-alpha", "task-001", reviewer="gpt", account="personal",
                model="gpt-6.1-sol", effort="high", base_sha="5f057638",
            ),
        )

    def test_attest_decodes_worktree_and_maps_lane_candidate_and_exit(self):
        worktree = WORKTREE + "-café"
        line = (
            f"{TIMESTAMP} event=attest v=1 rid=review-001 project=repo-alpha "
            f"id=task-001 wt_hex={worktree.encode('utf-8').hex()} cand=abc123 "
            "lane=gpt account=personal model=gpt-6.1-sol exit=0 "
            "report_sha256=deadbeef served_run=run-001"
        )
        self.assertEqual(
            parse_review_line(line),
            ReviewEvent(
                compute_line_hash("ocx-review.log", line), TIMESTAMP, "attest",
                "repo-alpha", "task-001", reviewer="gpt", account="personal",
                model="gpt-6.1-sol", candidate_sha="abc123", worktree=worktree,
                exit_code=0, served_run="run-001",
            ),
        )

    def test_override_maps_approval_and_round(self):
        line = (
            f"{TIMESTAMP} event=override project=repo-alpha id=task-001 "
            "approval=A111 round=4"
        )
        self.assertEqual(
            parse_review_line(line),
            ReviewEvent(
                compute_line_hash("ocx-review.log", line), TIMESTAMP, "override",
                "repo-alpha", "task-001", approval="A111", round_num=4,
            ),
        )

    def test_failed_attest_keeps_exit_code(self):
        parsed = parse_review_line(
            f"{TIMESTAMP} event=attest project=repo-alpha id=task-001 lane=gpt exit=2"
        )
        self.assertEqual(parsed.exit_code, 2)

    def test_corrupt_reviews_and_invalid_hex_are_rejected(self):
        base = f"{TIMESTAMP} event=attest project=repo-alpha id=task-001 lane=gpt exit=0"
        for line in (
            "", " \t", "garbage", f"{TIMESTAMP} project=repo-alpha reviewer=gpt",
            f"{TIMESTAMP} project=repo-alpha id=task-001",
            f"{TIMESTAMP} event=other project=repo-alpha id=task-001",
            base + " wt_hex=xyz", base + " wt_hex=ff", base + " wt_hex=1",
            base.replace("exit=0", "exit=bad"), base.replace(" exit=0", ""),
            f"{TIMESTAMP} event=override project=repo-alpha id=task-001 round=bad",
        ):
            with self.subTest(line=line):
                self.assertIsNone(parse_review_line(line))


class CutParserTests(unittest.TestCase):
    def make_line(self, timestamp="20261201T212917Z"):
        fields = {
            "v": "1", "kind": "cut", "t": timestamp,
            "project": "repo-alpha".encode().hex(), "id": "task-001".encode().hex(),
            "run": "run-001", "root": "/tmp/repos/repo-alpha".encode().hex(),
            "wt": WORKTREE.encode().hex(), "gitdir": "/tmp/git".encode().hex(),
            "ref": "main", "base": "abc123",
        }
        return " ".join(f"{name}={value}" for name, value in fields.items())

    def test_compact_cut_timestamp_and_hex_fields(self):
        line = self.make_line()
        self.assertEqual(
            parse_cut_line(line),
            CutEvent(
                compute_line_hash("ocx-base.log", line), "2026-12-01T21:29:17Z",
                "repo-alpha", "task-001", "run-001", "/tmp/repos/repo-alpha",
                WORKTREE, "main", "abc123",
            ),
        )

    def test_valid_iso_cut_timestamp_is_preserved(self):
        for timestamp in ("2026-12-01T21:29:17Z", "2026-12-01T14:29:17-0700"):
            with self.subTest(timestamp=timestamp):
                self.assertEqual(parse_cut_line(self.make_line(timestamp)).ts, timestamp)

    def test_optional_cut_paths_can_be_absent(self):
        line = (
            "v=1 kind=cut t=20261201T212917Z "
            f"project={'repo-alpha'.encode().hex()} id={'task-001'.encode().hex()} run=run-001"
        )
        parsed = parse_cut_line(line)
        self.assertIsNone(parsed.repo_root)
        self.assertIsNone(parsed.worktree)

    def test_every_hex_field_rejects_invalid_hex_or_utf8(self):
        fields = parse_kv_tokens(self.make_line())
        for name in ("project", "id", "root", "wt"):
            for bad_hex in ("gg", "ff", "123"):
                with self.subTest(name=name, bad_hex=bad_hex):
                    broken = dict(fields, **{name: bad_hex})
                    self.assertIsNone(parse_cut_line(" ".join(
                        f"{key}={value}" for key, value in broken.items()
                    )))

    def test_corrupt_and_truncated_cuts_are_rejected(self):
        for line in (
            "", " ", "v=1 kind=cut", self.make_line("20260230T212917Z"),
            self.make_line("broken"), self.make_line().replace("kind=cut", "kind=other"),
            self.make_line().replace("v=1", "v=2"),
            self.make_line().replace("run=run-001", "run="),
            self.make_line().replace("project=7265706f2d616c706861", "project="),
            self.make_line().replace("id=7461736b2d303031", "id="),
        ):
            with self.subTest(line=line):
                self.assertIsNone(parse_cut_line(line))


if __name__ == "__main__":
    unittest.main()
