"""BL-55: absolute rollover.max_context_tokens ceiling beside the percentage threshold."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ocx import harness_hooks
from ocx.config import load_config, save_config
from ocx.harness_hooks import handle_rollover_event
from ocx.rollover import evaluate_rollover_stop, record_subagent_start
from ocx.schema import OcxConfig, RolloverSpec
from ocx.universal_hook import handle_universal_hook

NOW = 1_000_000.0
CEILING = 90_000
WINDOW = 1_000_000


def claude_rows(tokens, model="model-x"):
    return [{"type": "assistant", "message": {"role": "assistant", "model": model, "usage": {
        "input_tokens": 5_000, "cache_creation_input_tokens": 10_000, "cache_read_input_tokens": tokens - 15_000}}}]


def codex_rows(tokens, window=WINDOW):
    return [{"type": "event_msg", "payload": {"type": "token_count", "info": {
        "last_token_usage": {"input_tokens": tokens}, "model_context_window": window}}}]


def agy_rows(tokens):
    return [{"type": "PLANNER_RESPONSE", "input_tokens": 5_000, "cache_read_tokens": tokens - 5_000}]


class RolloverCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bl55-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(os.path.realpath(tmp.name))
        env = patch.dict(os.environ, {"PITLOOP_PROFILES_PATH": str(self.root / "profiles.toml")})
        env.start()
        self.addCleanup(env.stop)
        for key in ("PITLOOP_CONTEXT_WINDOW", "PITLOOP_CTX_FILE_PREFIX", "PITLOOP_PROFILE", "OCX_ROLE"):
            os.environ.pop(key, None)
        self.state = self.root / "state"
        self.ctx = self.root / "ctx"
        self.ws = self.root / "ws"
        self.ctx.mkdir()
        self.ws.mkdir()
        self.transcript = self.root / "t.jsonl"
        self.settings = self.root / "settings.json"

    def write_transcript(self, rows):
        self.transcript.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")

    def write_statusline(self, sid="sid", **fields):
        (self.ctx / f"pitloop-ctx-{sid}.json").write_text(json.dumps({"ts": NOW, **fields}), encoding="utf-8")

    def session_state(self, sid="sid"):
        path = self.state / "sessions" / f"{sid}.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}

    def read(self, payload=None, **kwargs):
        return harness_hooks._read_context_pct(
            "sid", payload or {}, str(self.transcript), ctx_dirs=(self.ctx,), now_epoch=NOW,
            claude_settings_path=self.settings, **kwargs)

    def stop(self, harness="claude", sid="sid", payload=None, **kwargs):
        options = {"threshold_pct": 48, "max_context_tokens": CEILING, "now_epoch": NOW, **kwargs}
        return handle_rollover_event(
            harness, "stop",
            {"session_id": sid, "cwd": str(self.ws), "transcript_path": str(self.transcript), **(payload or {})},
            env={}, state_dir=self.state, ctx_dirs=(self.ctx,), spawn_clear=False,
            claude_settings_path=self.settings, **options)


class ConfigTests(RolloverCase):
    def load(self, rollover):
        path = self.root / "config.json"
        path.write_text(json.dumps({"rollover": rollover}), encoding="utf-8")
        return load_config(path)

    def test_old_config_defaults_to_disabled_and_omits_the_key(self):
        config = self.load({"threshold_pct": 48})
        self.assertEqual(config.rollover.max_context_tokens, 0)
        self.assertNotIn("max_context_tokens", config.to_dict()["rollover"])
        self.assertNotIn("max_context_tokens", RolloverSpec().to_dict())
        self.assertNotIn("rollover", OcxConfig().to_dict())

    def test_new_config_round_trips(self):
        config = self.load({"max_context_tokens": CEILING})
        self.assertEqual(config.rollover.max_context_tokens, CEILING)
        self.assertEqual(config.to_dict()["rollover"]["max_context_tokens"], CEILING)
        saved = self.root / "saved.json"
        save_config(config, saved)
        self.assertEqual(load_config(saved), config)

    def test_zero_is_accepted_and_invalid_values_are_rejected(self):
        self.assertEqual(self.load({"max_context_tokens": 0}).rollover, RolloverSpec())
        for value in (-1, True, False, "90k", 1.5, None):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "rollover.max_context_tokens"):
                self.load({"max_context_tokens": value})


class EvaluateTests(RolloverCase):
    def evaluate(self, pct, tokens, sid="sid", now=NOW, **kwargs):
        options = {"threshold_pct": 48, "hard_cap_pct": 75, "max_context_tokens": CEILING, **kwargs}
        return evaluate_rollover_stop(
            sid, context_pct=pct, context_tokens=tokens, state_dir=self.state, now_epoch=now, **options)

    def subagent(self, sid="sid", now=NOW):
        record_subagent_start(sid, "worker", state_dir=self.state, now_epoch=now)

    def test_ceiling_boundary_and_recorded_reason(self):
        self.assertEqual(self.evaluate(9, CEILING - 1).action, "noop")
        self.assertEqual(self.session_state(), {})
        decision = self.evaluate(9, CEILING)
        self.assertEqual((decision.action, decision.phase), ("request_handoff", "HANDOFF_REQUESTED"))
        self.assertIn("90000 tokens", decision.reason)
        self.assertIn("max_context_tokens 90000", decision.reason)
        state = self.session_state()
        self.assertEqual((state["context_tokens"], state["max_context_tokens"]), (CEILING, CEILING))

    def test_small_window_still_triggers_by_percentage(self):
        decision = self.evaluate(50, 64_000)
        self.assertEqual(decision.action, "request_handoff")
        self.assertEqual(decision.reason, "Context reached 50% (>= 48%)")
        self.assertNotIn("context_tokens", self.session_state())

    def test_unknown_tokens_use_percentages_only(self):
        self.assertEqual(self.evaluate(47, None).action, "noop")
        self.assertEqual(self.evaluate(48, None).action, "request_handoff")

    def test_none_phase_defers_then_scaled_hard_cap_forces(self):
        for tokens, action in ((95_000, "defer_for_subagents"), (140_624, "defer_for_subagents"),
                               (140_625, "request_handoff")):
            with self.subTest(tokens=tokens):
                sid = f"none-{tokens}"
                self.subagent(sid)
                decision = self.evaluate(15, tokens, sid=sid)
                self.assertEqual(decision.action, action)
                self.assertIn(f"{tokens} tokens", decision.reason)

    def test_deferred_phase_waits_then_scaled_hard_cap_forces(self):
        self.subagent()
        self.assertEqual(self.evaluate(10, 95_000).phase, "DEFERRED_SUBAGENT")
        self.assertEqual(self.evaluate(14, 140_624, now=NOW + 5).action, "defer_for_subagents")
        forced = self.evaluate(15, 140_625, now=NOW + 10)
        self.assertEqual((forced.action, forced.phase), ("request_handoff", "HANDOFF_REQUESTED"))
        self.assertIn("hard_cap_reached", forced.reason)
        self.assertIn("140625 tokens", forced.reason)
        self.assertEqual(self.session_state()["context_tokens"], 140_625)

    def test_handoff_requested_phase_respects_scaled_hard_cap(self):
        for tokens, action in ((140_624, "defer_for_subagents"), (140_625, "trigger_clear")):
            with self.subTest(tokens=tokens):
                sid = f"handoff-{tokens}"
                self.assertEqual(self.evaluate(10, 95_000, sid=sid).phase, "HANDOFF_REQUESTED")
                self.subagent(sid)
                self.assertEqual(self.evaluate(15, tokens, sid=sid, now=NOW + 5).action, action)

    def test_rolling_over_phase_respects_scaled_hard_cap(self):
        for tokens, phase, action in ((140_624, "DEFERRED_SUBAGENT", "defer_for_subagents"),
                                      (140_625, "ROLLING_OVER", "noop")):
            with self.subTest(tokens=tokens):
                sid = f"rolling-{tokens}"
                self.evaluate(10, 95_000, sid=sid)
                self.assertEqual(self.evaluate(10, 95_000, sid=sid, now=NOW + 1).phase, "ROLLING_OVER")
                self.subagent(sid)
                decision = self.evaluate(15, tokens, sid=sid, now=NOW + 5)
                self.assertEqual((decision.phase, decision.action), (phase, action))

    def test_token_fields_are_cleared_when_the_ceiling_no_longer_applies(self):
        self.subagent()
        self.evaluate(10, 95_000)
        self.assertIn("context_tokens", self.session_state())
        self.evaluate(5, 50_000, now=NOW + 5)
        self.assertNotIn("context_tokens", self.session_state())
        self.assertNotIn("max_context_tokens", self.session_state())

    def test_hard_cap_is_never_below_the_ceiling(self):
        self.subagent()
        self.assertEqual(self.evaluate(9, CEILING - 1, threshold_pct=75).action, "noop")
        self.assertEqual(self.evaluate(9, CEILING, threshold_pct=75).action, "request_handoff")

    def test_invalid_arguments_are_rejected(self):
        for value in (True, False, -1, 1.5, "90000", None):
            with self.subTest(max_context_tokens=value), self.assertRaisesRegex(ValueError, "max_context_tokens"):
                self.evaluate(10, 95_000, max_context_tokens=value)
        for value in (True, False, -1, 1.5, "95000"):
            with self.subTest(context_tokens=value), self.assertRaisesRegex(ValueError, "context_tokens"):
                self.evaluate(10, value)

    def test_disabled_ceiling_matches_the_percentage_only_behavior(self):
        self.subagent("new")
        self.subagent("old")
        for step, pct in enumerate((10, 47, 48, 74, 75, 75, 75)):
            now = NOW + step
            new = self.evaluate(pct, 5_000_000, sid="new", now=now, max_context_tokens=0).to_dict()
            old = evaluate_rollover_stop(
                "old", context_pct=pct, threshold_pct=48, hard_cap_pct=75, state_dir=self.state, now_epoch=now,
            ).to_dict()
            self.assertEqual({**new, "session_id": ""}, {**old, "session_id": ""})
            self.assertEqual({**self.session_state("new"), "session_id": ""},
                             {**self.session_state("old"), "session_id": ""})
        self.assertEqual(new["phase"], "ROLLING_OVER")


class ReadContextTests(RolloverCase):
    def test_direct_payload_token_sources(self):
        usage = {"input_tokens": 5_000, "cache_creation_input_tokens": 10_000, "cache_read_input_tokens": 80_000,
                 "output_tokens": 7_000}
        for payload in ({"context_tokens": 95_000}, {"used_tokens": 95_000}, {"total_tokens": 95_000},
                        {"context_window": {"used_tokens": 95_000}}, {"context_window": {"current_usage": 95_000}},
                        {"context_window": {"current_usage": usage, "used_percentage": 0}}):
            with self.subTest(payload=payload):
                pct, meta = self.read(payload)
                self.assertEqual(pct, round(95_000 * 100 / WINDOW))
                self.assertEqual(meta, {"context_tokens": 95_000, "context_window_tokens": WINDOW})

    def test_direct_payload_ignores_bools_and_non_ints(self):
        usage = {"input_tokens": True, "cache_creation_input_tokens": "9", "cache_read_input_tokens": 95_000}
        self.assertEqual(self.read({"context_window": {"current_usage": usage}})[1]["context_tokens"], 95_000)
        for payload in ({"context_tokens": True}, {"used_tokens": "95000"}, {"total_tokens": 1.5},
                        {"context_window": {"current_usage": None}}, {"context_window": "bad"}):
            with self.subTest(payload=payload):
                self.assertEqual(self.read(payload), (0, {}))

    def test_direct_payload_percentage_keeps_meta(self):
        pct, meta = self.read({"pct": 40, "context_tokens": 80_000, "model": "model-x",
                               "context_window": {"context_window_size": 200_000}})
        self.assertEqual(pct, 40)
        self.assertEqual(meta, {"context_tokens": 80_000, "context_window_tokens": 200_000, "model": "model-x"})

    def test_direct_payload_window_beats_model_settings(self):
        self.settings.write_text(json.dumps({"modelSettings": {"model-x": {"autoCompactWindow": 500_000}}}))
        payload = {"context_tokens": 100_000, "model": {"id": "model-x"}}
        self.assertEqual(self.read(payload)[0], 20)
        self.assertEqual(self.read({**payload, "context_window_tokens": 200_000})[0], 50)

    def test_statusline_tokens_windows_and_session_fields(self):
        for key in ("context_tokens", "used_tokens", "tokens", "total_tokens"):
            for window_key in ("context_window_tokens", "window", "max_tokens"):
                with self.subTest(key=key, window_key=window_key):
                    self.write_statusline(pct=0, session_name="lead", **{key: 95_000, window_key: 200_000})
                    pct, meta = self.read()
                    self.assertEqual(pct, round(95_000 * 100 / 200_000))
                    self.assertEqual((meta["context_tokens"], meta["context_window_tokens"]), (95_000, 200_000))
                    self.assertEqual(meta["session_name"], "lead")

    def test_zero_stale_or_bad_statusline_does_not_leak_into_transcript_meta(self):
        self.write_transcript(claude_rows(95_000))
        expected = {"context_tokens": 95_000, "context_window_tokens": WINDOW, "model": "model-x"}
        for fields in ({"pct": 0, "context_window_tokens": 200_000, "model": "other"},
                       {"pct": 80, "context_tokens": 800_000, "ts": NOW - 100_000},
                       {"pct": "n/a", "window": 5}, {"pct": [1], "tokens": True}):
            with self.subTest(fields=fields):
                self.write_statusline(**fields)
                pct, meta = self.read()
                self.assertEqual(pct, round(95_000 * 100 / WINDOW))
                self.assertEqual(meta, expected)


class StopEventTests(RolloverCase):
    TRANSCRIPTS = (("claude", claude_rows, "block"), ("codex", codex_rows, "block"), ("agy", agy_rows, "continue"))

    def test_large_window_transcripts_trigger_only_above_the_ceiling(self):
        for harness, rows, blocked in self.TRANSCRIPTS:
            with self.subTest(harness=harness):
                self.write_transcript(rows(85_000))
                self.assertEqual(self.stop(harness, sid=harness), {})
                self.assertEqual(self.session_state(harness), {})
                self.write_transcript(rows(95_000))
                self.assertEqual(self.stop(harness, sid=harness)["decision"], blocked)
                state = self.session_state(harness)
                self.assertEqual((state["phase"], state["context_tokens"]), ("HANDOFF_REQUESTED", 95_000))

    def test_disabled_ceiling_keeps_large_window_transcripts_quiet(self):
        for harness, rows, blocked in self.TRANSCRIPTS:
            with self.subTest(harness=harness):
                self.write_transcript(rows(470_000))
                self.assertEqual(self.stop(harness, sid=harness, max_context_tokens=0), {})
                self.write_transcript(rows(490_000))
                self.assertEqual(self.stop(harness, sid=harness, max_context_tokens=0)["decision"], blocked)

    def test_small_window_triggers_by_percentage(self):
        self.write_transcript(codex_rows(64_000, window=128_000))
        self.assertEqual(self.stop("codex")["decision"], "block")
        self.assertNotIn("context_tokens", self.session_state())

    def test_claude_current_usage_payload_triggers(self):
        usage = {"input_tokens": 5_000, "cache_creation_input_tokens": 10_000, "cache_read_input_tokens": 80_000}
        for sid, extra in (("omitted", {}), ("zero", {"used_percentage": 0})):
            with self.subTest(sid=sid):
                out = self.stop(sid=sid, payload={"context_window": {"current_usage": usage, **extra}})
                self.assertEqual(out["decision"], "block")
                self.assertGreater(self.session_state(sid)["pct"], 0)

    def test_percentage_only_statusline_is_estimated_from_the_window(self):
        self.write_statusline(pct=10)
        self.assertEqual(self.stop()["decision"], "block")
        self.assertEqual(self.session_state()["context_tokens"], 100_000)
        self.write_statusline(sid="small", pct=40)
        self.assertEqual(self.stop(sid="small", context_window_tokens=200_000), {})

    def test_percentage_only_payload_uses_its_own_window(self):
        payload = {"context_window": {"used_percentage": 40, "context_window_size": 200_000}}
        self.assertEqual(self.stop(payload=payload), {})
        payload["context_window"]["context_window_size"] = 250_000
        self.assertEqual(self.stop(payload=payload)["decision"], "block")

    def test_token_only_statusline_triggers(self):
        self.write_statusline(pct=0, context_tokens=95_000)
        self.assertEqual(self.stop()["decision"], "block")
        self.assertEqual(self.session_state()["context_tokens"], 95_000)


class UniversalHookTests(RolloverCase):
    def hook(self, sid, rollover):
        config = self.root / "config.json"
        config.write_text(json.dumps({"rollover": rollover}), encoding="utf-8")
        self.write_transcript(codex_rows(95_000))
        payload = {"session_id": sid, "cwd": str(self.ws), "transcript_path": str(self.transcript)}
        return handle_universal_hook(
            "stop", payload, harness="codex", cwd=self.ws, env={}, config_path=config,
            db_path=self.root / "absent.db", state_dir=self.state, spawn_clear=False, now_epoch=NOW)

    def test_old_and_new_config_end_to_end(self):
        self.assertEqual(self.hook("old", {"threshold_pct": 48}), ("codex", {}))
        self.assertEqual(self.session_state("old"), {})
        harness, response = self.hook("new", {"threshold_pct": 48, "max_context_tokens": CEILING})
        self.assertEqual((harness, response["decision"]), ("codex", "block"))
        self.assertEqual(self.session_state("new")["max_context_tokens"], CEILING)

    def test_ceiling_is_forwarded_only_when_enabled(self):
        for rollover, expected in (({}, None), ({"max_context_tokens": 0}, None),
                                   ({"max_context_tokens": CEILING}, CEILING)):
            with self.subTest(rollover=rollover), patch(
                "ocx.harness_hooks.handle_rollover_event", return_value={},
            ) as handler:
                self.hook("forward", rollover)
                self.assertEqual(handler.call_args.kwargs.get("max_context_tokens"), expected)


if __name__ == "__main__":
    unittest.main()
