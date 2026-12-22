"""Test task traces, standard OTLP JSON, and local exporters."""

from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import urllib.error

from ocx.otel import (
    build_otlp_payload, build_task_spans, export_otlp_http, export_otlp_jsonl,
    iso_to_unix_nano, make_span_id, make_trace_id, render_ascii_waterfall,
)
from ocx.schema import SQLITE_DDL, TraceSpan


NANOSECONDS = 1_000_000_000
PROJECT = "sample-project"
TASK_ID = "task-001"


def sample_span(**changes):
    span = TraceSpan(
        make_trace_id(PROJECT, TASK_ID), make_span_id("root"), None, "ocx.task", "INTERNAL",
        0, NANOSECONDS, "OK", {"ocx.project": PROJECT, "ocx.task_id": TASK_ID},
    )
    return replace(span, **changes)


class IdentifierAndTimeTests(unittest.TestCase):
    def test_trace_id_matches_namespaced_sha256(self):
        trace_id = make_trace_id(PROJECT, TASK_ID)
        expected = hashlib.sha256(f"ocx:trace:{PROJECT}/{TASK_ID}".encode()).hexdigest()[:32]
        self.assertEqual(trace_id, expected)
        self.assertRegex(trace_id, r"^[0-9a-f]{32}$")
        self.assertNotEqual(trace_id, "0" * 32)
        self.assertEqual(trace_id, make_trace_id(PROJECT, TASK_ID))
        self.assertNotEqual(trace_id, make_trace_id("other-project", TASK_ID))
        self.assertNotEqual(trace_id, make_trace_id(PROJECT, "other-task"))

    def test_span_id_matches_namespaced_sha256(self):
        span_id = make_span_id("verification:1")
        self.assertEqual(span_id, hashlib.sha256(b"ocx:span:verification:1").hexdigest()[:16])
        self.assertRegex(span_id, r"^[0-9a-f]{16}$")
        self.assertNotEqual(span_id, "0" * 16)
        self.assertEqual(span_id, make_span_id("verification:1"))
        self.assertNotEqual(span_id, make_span_id("verification:2"))

    def test_all_zero_digest_is_replaced_with_valid_identifiers(self):
        with patch("ocx.otel.hashlib.sha256") as digest:
            digest.return_value.hexdigest.return_value = "0" * 64
            self.assertEqual(make_trace_id(PROJECT, TASK_ID), "0" * 31 + "1")
            self.assertEqual(make_span_id("sample"), "0" * 15 + "1")

    def test_timezones_compact_and_naive_utc(self):
        expected = 1_704_067_200 * NANOSECONDS
        for timestamp in (
            "2024-01-01T00:00:00Z", "2024-01-01T02:30:00+02:30",
            "2023-12-31T17:00:00-07:00", "20240101T000000Z", "2024-01-01T00:00:00",
        ):
            with self.subTest(timestamp=timestamp):
                self.assertEqual(iso_to_unix_nano(timestamp), expected)

    def test_subseconds_preserve_integer_nanoseconds(self):
        expected = 1_704_067_200 * NANOSECONDS
        for fraction, extra in (("1", 100_000_000), ("123456", 123_456_000),
                                ("123456789", 123_456_789), ("123456789123", 123_456_789)):
            with self.subTest(fraction=fraction):
                self.assertEqual(iso_to_unix_nano(f"2024-01-01T00:00:00.{fraction}Z"), expected + extra)
                self.assertEqual(iso_to_unix_nano(f"2024-01-01T01:00:00.{fraction}+01:00"), expected + extra)
        self.assertEqual(iso_to_unix_nano("1970-01-01T00:00:00.000000001Z"), 1)

    def test_invalid_missing_and_pre_epoch_times_are_safe(self):
        for timestamp in (None, "", "not-a-time", "2024-99-99T00:00:00Z"):
            with self.subTest(timestamp=timestamp):
                self.assertEqual(iso_to_unix_nano(timestamp, fallback_nano=42), 42)
                self.assertEqual(iso_to_unix_nano(timestamp, fallback_nano=-10), 0)
        self.assertEqual(iso_to_unix_nano("1969-12-31T23:59:59.999999999Z"), 0)
        self.assertEqual(iso_to_unix_nano("1970-01-01T00:00:00Z"), 0)


class TaskSpanTests(unittest.TestCase):
    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)
        self.connection.executescript(SQLITE_DDL)

    def insert(self, table, **values):
        values = {"project": PROJECT, "task_id": TASK_ID, **values}
        columns = ", ".join(values)
        placeholders = ", ".join("?" for value in values)
        self.connection.execute(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values()))

    def seed_task(self, **changes):
        values = dict(repo_root="sample-repo", branch="feature/sample", base_ref="main", goal="Test tracing",
                      executor="codex", tier=3, state="failed", created_at="2024-01-01T00:00:05Z",
                      updated_at="2024-01-01T00:00:15Z", completed_at="2024-01-01T00:00:15Z")
        self.insert("tasks", **{**values, **changes})

    def seed_verification(self, **changes):
        values = dict(base_sha="base123", head_sha="head456", passed=0, checks_json="[]", secret_count=1,
                      scope_violation_count=2, duration_sec=4, created_at="2024-01-01T00:00:06Z")
        self.insert("verifications", **{**values, **changes})

    def seed_review(self, **changes):
        values = dict(round_num=2, reviewer="claude", model="review-model", base_sha="base123", head_sha="head456",
                      verdict="approve", blocker_count=0, note_count=1, summary="Approved", duration_sec=2,
                      created_at="2024-01-01T00:00:18Z")
        self.insert("critic_reviews", **{**values, **changes})

    def seed_tokens(self, **changes):
        values = dict(turn_key="turn-1", harness="codex", session_id="session-1", ts="2024-01-01T00:00:10Z",
                      role="assistant", model="worker-model", input_tokens=80, cache_read_tokens=50,
                      output_tokens=30, total_tokens=160)
        self.insert("token_turns", **{**values, **changes})

    def seed_full_history(self):
        self.seed_task()
        self.insert("task_events", from_state="queued", to_state="running", source="run", reason="Started",
                    created_at="2024-01-01T00:00:04Z")
        self.insert("task_events", from_state="running", to_state="failed", source="verify", reason="Check failed",
                    created_at="2024-01-01T00:00:17Z")
        self.seed_verification()
        self.seed_review()
        self.insert("shunt_events", ts="2024-01-01T00:00:09Z", action="block_redirect", tool_name="Read",
                    line_count=900, tokens_saved=700, duration_ms=250)
        self.seed_tokens()
        self.seed_tokens(turn_key="turn-2", total_tokens=240, cache_read_tokens=20, output_tokens=40)
        self.seed_task(project="other-project", state="running")
        self.seed_tokens(project="other-project", turn_key="unrelated", total_tokens=99999)
        self.insert("shunt_events", task_id="unrelated", ts="2024-01-01T00:01:00Z", action="pass", tool_name="Read")

    def test_full_tree_has_expected_names_statuses_attributes_and_tokens(self):
        self.seed_full_history()
        spans = build_task_spans(self.connection, PROJECT, TASK_ID)
        self.assertEqual(len(spans), 6)
        root = spans[0]
        self.assertEqual((root.name, root.kind, root.parent_span_id, root.status_code),
                         ("ocx.task", "INTERNAL", None, "ERROR"))
        self.assertEqual(root.attributes, {
            "ocx.project": PROJECT, "ocx.task_id": TASK_ID, "ocx.executor": "codex", "ocx.tier": 3,
            "ocx.state": "failed", "ocx.tokens.total": 400, "ocx.tokens.cache_read": 70, "ocx.tokens.output": 70,
            "pitloop.telemetry.freshness": "never_synced", "pitloop.telemetry.attribution": "matched_stale",
        })
        by_name = {span.name: span for span in spans}
        self.assertEqual(set(by_name), {"ocx.task", "ocx.verify", "ocx.event.running", "ocx.event.failed",
                                        "ocx.review.r2", "ocx.shunt.block_redirect"})
        event = by_name["ocx.event.failed"]
        self.assertEqual(event.status_code, "ERROR")
        self.assertEqual(event.attributes, {"from_state": "running", "to_state": "failed", "source": "verify", "reason": "Check failed"})
        self.assertEqual(by_name["ocx.event.running"].status_code, "OK")
        verification = by_name["ocx.verify"]
        self.assertEqual(verification.status_code, "ERROR")
        self.assertIs(verification.attributes["passed"], False)
        self.assertEqual(verification.attributes["base_sha"], "base123")
        self.assertEqual(verification.attributes["head_sha"], "head456")
        self.assertEqual(verification.attributes["secret_count"], 1)
        self.assertEqual(verification.attributes["scope_violation_count"], 2)
        self.assertEqual(by_name["ocx.review.r2"].status_code, "OK")
        self.assertEqual(by_name["ocx.review.r2"].attributes["round_num"], 2)
        self.assertEqual(by_name["ocx.review.r2"].attributes["reviewer"], "claude")
        self.assertEqual(by_name["ocx.review.r2"].attributes["note_count"], 1)
        self.assertEqual(by_name["ocx.shunt.block_redirect"].attributes["tokens_saved"], 700)
        self.assertEqual(by_name["ocx.shunt.block_redirect"].attributes["tool_name"], "Read")
        self.assertTrue(all(span.parent_span_id == root.span_id for span in spans[1:]))
        self.assertTrue(all(span.trace_id == root.trace_id for span in spans))
        self.assertEqual(len({span.span_id for span in spans}), len(spans))
        self.assertEqual(spans, build_task_spans(self.connection, PROJECT, TASK_ID))

    def test_durations_root_bounds_and_child_order(self):
        self.seed_full_history()
        spans = build_task_spans(self.connection, PROJECT, TASK_ID)
        root = spans[0]
        self.assertEqual(root.start_time_unix_nano, iso_to_unix_nano("2024-01-01T00:00:02Z"))
        self.assertEqual(root.end_time_unix_nano, iso_to_unix_nano("2024-01-01T00:00:20Z"))
        by_name = {span.name: span for span in spans}
        self.assertEqual(by_name["ocx.verify"].end_time_unix_nano - by_name["ocx.verify"].start_time_unix_nano, 4 * NANOSECONDS)
        self.assertEqual(by_name["ocx.review.r2"].end_time_unix_nano - by_name["ocx.review.r2"].start_time_unix_nano, 2 * NANOSECONDS)
        self.assertEqual(by_name["ocx.shunt.block_redirect"].end_time_unix_nano - by_name["ocx.shunt.block_redirect"].start_time_unix_nano, 250_000_000)
        self.assertEqual([span.start_time_unix_nano for span in spans[1:]], sorted(span.start_time_unix_nano for span in spans[1:]))
        for span in spans:
            self.assertLessEqual(root.start_time_unix_nano, span.start_time_unix_nano)
            self.assertLessEqual(span.start_time_unix_nano, span.end_time_unix_nano)
            self.assertGreaterEqual(root.end_time_unix_nano, span.end_time_unix_nano)

    def test_successful_verification_failed_review_and_root(self):
        self.seed_task(state="ready_to_merge")
        self.seed_verification(passed=1)
        self.seed_review(verdict="changes_requested", blocker_count=2)
        by_name = {span.name: span for span in build_task_spans(self.connection, PROJECT, TASK_ID)}
        self.assertEqual(by_name["ocx.task"].status_code, "OK")
        self.assertEqual(by_name["ocx.verify"].status_code, "OK")
        self.assertIs(by_name["ocx.verify"].attributes["passed"], True)
        self.assertEqual(by_name["ocx.review.r2"].status_code, "ERROR")
        self.assertEqual(by_name["ocx.review.r2"].attributes["blocker_count"], 2)

    def test_empty_database_and_unknown_task_return_empty(self):
        self.assertEqual(build_task_spans(self.connection, PROJECT, TASK_ID), [])
        self.seed_full_history()
        self.assertEqual(build_task_spans(self.connection, PROJECT, "unknown"), [])
        self.assertEqual(build_task_spans(self.connection, "unknown", TASK_ID), [])
        self.assertEqual(build_task_spans(self.connection, "' OR 1=1 --", TASK_ID), [])

    def test_legacy_events_build_root_without_managed_task(self):
        self.insert("task_events", to_state="failed", source="legacy", reason="Stopped", created_at="20240101T000010Z")
        root, event = build_task_spans(self.connection, PROJECT, TASK_ID)
        self.assertEqual(root.attributes["ocx.state"], "failed")
        self.assertEqual(root.status_code, "ERROR")
        self.assertEqual(event.parent_span_id, root.span_id)
        self.assertEqual(root.start_time_unix_nano, event.start_time_unix_nano)

    def test_legacy_dispatch_and_launch_metadata(self):
        self.insert("dispatches", line_hash="start", ts="20240101T000001Z", event="start", run_id="run-1", tier=2)
        self.insert("launches", line_hash="launch", ts="20240101T000000Z", executor="claude", model="worker-model")
        root = build_task_spans(self.connection, PROJECT, TASK_ID)[0]
        self.assertEqual(root.attributes["ocx.state"], "running")
        self.assertEqual(root.attributes["ocx.executor"], "claude")
        self.assertEqual(root.attributes["ocx.tier"], 2)
        self.insert("dispatches", line_hash="exit", ts="20240101T000003Z", event="exit", run_id="run-1", tier=2, exit_code=1)
        root = build_task_spans(self.connection, PROJECT, TASK_ID)[0]
        self.assertEqual(root.status_code, "ERROR")
        self.assertEqual(root.end_time_unix_nano, iso_to_unix_nano("20240101T000003Z"))
        self.connection.execute("UPDATE dispatches SET exit_code = 0 WHERE event = 'exit'")
        self.assertEqual(build_task_spans(self.connection, PROJECT, TASK_ID)[0].status_code, "OK")

    def test_token_only_history_still_has_a_root(self):
        self.seed_tokens()
        spans = build_task_spans(self.connection, PROJECT, TASK_ID)
        self.assertEqual(len(spans), 1)
        self.assertEqual(spans[0].attributes["ocx.tokens.total"], 160)
        self.assertEqual(spans[0].start_time_unix_nano, iso_to_unix_nano("20240101T000010Z"))

    def test_missing_tables_and_partial_legacy_columns(self):
        legacy = sqlite3.connect(":memory:")
        self.addCleanup(legacy.close)
        self.assertEqual(build_task_spans(legacy, PROJECT, TASK_ID), [])
        legacy.execute("CREATE TABLE tasks (old_id TEXT)")
        legacy.execute("CREATE TABLE task_events (project TEXT, task_id TEXT, to_state TEXT, created_at TEXT)")
        legacy.execute("INSERT INTO task_events VALUES (?, ?, ?, ?)", (PROJECT, TASK_ID, "running", "20240101T000000Z"))
        spans = build_task_spans(legacy, PROJECT, TASK_ID)
        self.assertEqual([span.name for span in spans], ["ocx.task", "ocx.event.running"])
        self.assertEqual(spans, build_task_spans(legacy, PROJECT, TASK_ID))
        self.assertEqual(spans[1].attributes, {"to_state": "running"})

    def test_read_preserves_connection_row_factory_and_database(self):
        self.seed_full_history()
        factory = lambda cursor, row: tuple(row)
        self.connection.row_factory = factory
        changes_before = self.connection.total_changes
        self.assertEqual(len(build_task_spans(self.connection, PROJECT, TASK_ID)), 6)
        self.assertIs(self.connection.row_factory, factory)
        self.assertEqual(self.connection.total_changes, changes_before)

    def test_reversed_root_times_and_negative_or_invalid_durations(self):
        self.seed_task(created_at="2024-01-01T00:00:15Z", updated_at="2024-01-01T00:00:05Z", completed_at=None)
        self.seed_verification(duration_sec=-5)
        self.seed_review(duration_sec="invalid")
        spans = build_task_spans(self.connection, PROJECT, TASK_ID)
        for span in spans:
            self.assertGreaterEqual(span.end_time_unix_nano, span.start_time_unix_nano)
        self.assertEqual(spans[0].start_time_unix_nano, iso_to_unix_nano("20240101T000006Z"))
        for span in spans[1:]:
            self.assertEqual(span.end_time_unix_nano, span.start_time_unix_nano)

    def test_duration_before_epoch_clamps_to_zero(self):
        self.seed_verification(created_at="1970-01-01T00:00:01Z", duration_sec=5)
        spans = build_task_spans(self.connection, PROJECT, TASK_ID)
        self.assertEqual(spans[0].start_time_unix_nano, 0)
        self.assertEqual(spans[1].start_time_unix_nano, 0)
        self.assertEqual(spans[1].end_time_unix_nano, NANOSECONDS)

    def test_missing_invalid_times_and_nonfinite_duration(self):
        self.seed_task(created_at="invalid", updated_at="invalid", completed_at=None)
        self.seed_verification(created_at="invalid", duration_sec=float("inf"))
        spans = build_task_spans(self.connection, PROJECT, TASK_ID)
        self.assertTrue(all(span.start_time_unix_nano == span.end_time_unix_nano == 0 for span in spans))

    def test_child_ids_stay_stable_when_other_history_is_added(self):
        self.seed_verification()
        before = build_task_spans(self.connection, PROJECT, TASK_ID)[1].span_id
        self.seed_verification(created_at="2024-01-01T00:00:01Z")
        spans = build_task_spans(self.connection, PROJECT, TASK_ID)
        matching = [span for span in spans[1:] if span.end_time_unix_nano == iso_to_unix_nano("20240101T000006Z")]
        self.assertEqual(matching[0].span_id, before)


class PayloadAndExporterTests(unittest.TestCase):
    def test_otlp_resource_scope_types_timestamps_and_parent(self):
        root = sample_span(attributes={"text": "sample", "count": 42, "ratio": 1.25, "passed": True,
                                       "failed": False, "missing": None}, start_time_unix_nano=1234567890123456789)
        child = sample_span(span_id=make_span_id("child"), parent_span_id=root.span_id, status_code="ERROR")
        payload = build_otlp_payload([root, child], service_name="trace-service", service_version="1.2.3")
        resource = payload["resourceSpans"][0]
        self.assertEqual(resource["resource"]["attributes"], [
            {"key": "service.name", "value": {"stringValue": "trace-service"}},
            {"key": "service.version", "value": {"stringValue": "1.2.3"}},
        ])
        scope = resource["scopeSpans"][0]
        self.assertEqual(scope["scope"], {"name": "trace-service", "version": "1.2.3"})
        encoded_root, encoded_child = scope["spans"]
        self.assertEqual(encoded_root["startTimeUnixNano"], "1234567890123456789")
        self.assertEqual(encoded_root["endTimeUnixNano"], str(NANOSECONDS))
        self.assertEqual(encoded_root["traceId"], root.trace_id)
        self.assertEqual(encoded_root["spanId"], root.span_id)
        self.assertNotIn("parentSpanId", encoded_root)
        self.assertEqual(encoded_child["parentSpanId"], root.span_id)
        self.assertEqual(encoded_root["kind"], 1)
        self.assertEqual(encoded_root["status"], {"code": 1})
        self.assertEqual(encoded_child["status"], {"code": 2})
        typed = {item["key"]: item["value"] for item in encoded_root["attributes"]}
        self.assertEqual(typed, {"text": {"stringValue": "sample"}, "count": {"intValue": "42"},
                                 "ratio": {"doubleValue": 1.25}, "passed": {"boolValue": True}, "failed": {"boolValue": False}})
        self.assertEqual(json.loads(json.dumps(payload)), payload)

    def test_default_service_empty_payload_and_unset_status(self):
        payload = build_otlp_payload([sample_span(status_code="UNSET")])
        scope = payload["resourceSpans"][0]["scopeSpans"][0]
        self.assertEqual(scope["scope"], {"name": "ocx", "version": "0.2.0"})
        self.assertEqual(scope["spans"][0]["status"], {"code": 0})
        self.assertEqual(build_otlp_payload([])["resourceSpans"][0]["scopeSpans"][0]["spans"], [])

    def test_jsonl_creates_parent_and_appends_compact_utf8_lines(self):
        payload = build_otlp_payload([sample_span(attributes={"label": "café"})])
        with tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent) as directory:
            output_path = Path(directory) / "nested" / "trace.jsonl"
            self.assertEqual(export_otlp_jsonl(payload, output_path), output_path)
            export_otlp_jsonl(payload, output_path)
            content = output_path.read_text(encoding="utf-8")
            self.assertTrue(content.endswith("\n"))
            lines = content.splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual([json.loads(line) for line in lines], [payload, payload])
            self.assertTrue(all(line == json.dumps(payload, ensure_ascii=False, separators=(",", ":")) for line in lines))
            self.assertIn("café", content)

    def test_http_success_request_headers_body_timeout_and_close(self):
        payload = build_otlp_payload([sample_span()])
        response = Mock(status=200)
        opener = Mock(return_value=response)
        result = export_otlp_http(payload, "https://collector.invalid/v1/traces", headers={"X-Test": "sample"}, timeout_sec=2.5, opener=opener)
        self.assertEqual(result, (True, "Exported OTLP trace (HTTP 200)"))
        request = opener.call_args.args[0]
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.full_url, "https://collector.invalid/v1/traces")
        self.assertEqual(request.get_header("Content-type"), "application/json")
        self.assertEqual(request.get_header("X-test"), "sample")
        self.assertEqual(json.loads(request.data.decode("utf-8")), payload)
        self.assertEqual(opener.call_args.kwargs, {"timeout": 2.5})
        response.close.assert_called_once_with()

    def test_http_accepts_all_success_statuses_and_getcode_response(self):
        for status in (201, 204, 299):
            with self.subTest(status=status):
                response = Mock(status=None)
                response.getcode.return_value = status
                result = export_otlp_http({}, "http://collector.invalid/v1/traces", opener=Mock(return_value=response))
                self.assertEqual(result, (True, f"Exported OTLP trace (HTTP {status})"))

    def test_http_injected_opener_accepts_minimal_response(self):
        opener = Mock(return_value=SimpleNamespace(status=200))
        self.assertEqual(export_otlp_http({}, "https://collector.invalid", opener=opener),
                         (True, "Exported OTLP trace (HTTP 200)"))

    def test_http_non_success_response_is_reported_and_closed(self):
        for status in (199, 300, 500):
            with self.subTest(status=status):
                response = Mock(status=status)
                success, message = export_otlp_http({}, "https://collector.invalid", opener=Mock(return_value=response))
                self.assertFalse(success)
                self.assertIn(f"HTTP {status}", message)
                response.close.assert_called_once_with()

    def test_http_error_exception_is_reported(self):
        error = urllib.error.HTTPError("https://collector.invalid", 500, "Server error", {}, None)
        success, message = export_otlp_http({}, "https://collector.invalid", opener=Mock(side_effect=error))
        self.assertFalse(success)
        self.assertIn("HTTP 500", message)
        self.assertIn("Server error", message)

    def test_http_network_errors_and_timeouts_are_reported(self):
        for error in (urllib.error.URLError("offline"), TimeoutError("timed out"),
                      urllib.error.URLError(TimeoutError("timed out")), OSError("connection reset")):
            with self.subTest(error=error):
                success, message = export_otlp_http({}, "https://collector.invalid", opener=Mock(side_effect=error))
                self.assertFalse(success)
                self.assertIn("OTLP export failed", message)
                self.assertIn(str(error), message)

    def test_http_invalid_schemes_are_refused_without_opening(self):
        opener = Mock()
        for endpoint in ("file:///trace.json", "ftp://collector.invalid", "collector.invalid", "", "HTTPS://collector.invalid"):
            with self.subTest(endpoint=endpoint):
                success, message = export_otlp_http({}, endpoint, opener=opener)
                self.assertFalse(success)
                self.assertIn("http:// or https://", message)
        opener.assert_not_called()

    def test_default_opener_is_mocked(self):
        with patch("ocx.otel.urllib.request.urlopen", return_value=Mock(status=200)) as opener:
            self.assertTrue(export_otlp_http({}, "https://collector.invalid")[0])
            self.assertEqual(opener.call_args.kwargs, {"timeout": 5.0})

    def test_malformed_http_url_returns_failure(self):
        opener = Mock()
        success, message = export_otlp_http({}, "http://", opener=opener)
        self.assertFalse(success)
        self.assertIn("OTLP export failed", message)
        opener.assert_not_called()


class WaterfallTests(unittest.TestCase):
    def test_multi_span_header_hierarchy_status_and_aligned_bars(self):
        root = sample_span(end_time_unix_nano=2 * NANOSECONDS)
        child = sample_span(span_id=make_span_id("child"), parent_span_id=root.span_id, name="ocx.verify",
                            start_time_unix_nano=500_000_000, end_time_unix_nano=NANOSECONDS, status_code="ERROR")
        rendered = render_ascii_waterfall([root, child], width=76)
        header, root_row, child_row = rendered.splitlines()
        self.assertEqual(header, f"Trace {root.trace_id[:16]}... · {PROJECT}/{TASK_ID} · total 2.0s · 2 spans")
        self.assertIn("ocx.task", root_row)
        self.assertIn("├─ ocx.verify", child_row)
        self.assertIn("[OK ]", root_row)
        self.assertIn("[ERR]", child_row)
        self.assertIn("500ms", child_row)
        self.assertEqual(len(root_row), 76)
        self.assertEqual(len(child_row), 76)
        self.assertEqual(root_row.index("[OK ]"), child_row.index("[ERR]"))
        root_bar = root_row.rsplit(" [", 1)[1][:-1]
        child_bar = child_row.rsplit(" [", 1)[1][:-1]
        self.assertEqual(root_bar, "█" * len(root_bar))
        expected_start = len(root_bar) // 4
        expected_end = (len(root_bar) + 1) // 2
        self.assertEqual(child_bar, "·" * expected_start + "█" * (expected_end - expected_start) + "·" * (len(root_bar) - expected_end))

    def test_zero_duration_traces_render_without_division_by_zero(self):
        root = sample_span(start_time_unix_nano=42, end_time_unix_nano=42)
        child = sample_span(parent_span_id=root.span_id, span_id=make_span_id("instant"), name="ocx.event.running",
                            start_time_unix_nano=42, end_time_unix_nano=42)
        rendered = render_ascii_waterfall([root, child])
        self.assertIn("total 0ms · 2 spans", rendered)
        for row in rendered.splitlines()[1:]:
            self.assertIn("0ms", row)
            self.assertEqual(row.count("█"), 1)
            self.assertEqual(len(row), 76)

    def test_endpoint_event_remains_visible_and_narrow_width_is_safe(self):
        root = sample_span()
        child = sample_span(parent_span_id=root.span_id, name="ocx.event.ready_to_merge",
                            start_time_unix_nano=NANOSECONDS, end_time_unix_nano=NANOSECONDS, status_code="UNSET")
        rendered = render_ascii_waterfall([root, child], width=48)
        rows = rendered.splitlines()[1:]
        self.assertTrue(all(len(row) == 48 for row in rows))
        self.assertTrue(rows[1].endswith("█]"))
        self.assertIn("[---]", rows[1])
        self.assertTrue(render_ascii_waterfall([root], width=1))

    def test_empty_spans(self):
        self.assertEqual(render_ascii_waterfall([]), "No spans.")

    def test_human_durations(self):
        self.assertIn("12ms", render_ascii_waterfall([sample_span(end_time_unix_nano=12_000_000)]))
        self.assertIn("1.4s", render_ascii_waterfall([sample_span(end_time_unix_nano=1_400_000_000)]))


if __name__ == "__main__":
    unittest.main()
