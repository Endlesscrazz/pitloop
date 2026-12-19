"""Packet 2a: the pure failover cooldown store, registry-backed chain derivation, config and settings.

Hermetic: no agent binary, no herdr, an injected clock, and every path under a per-test root
(tests._isolation). The only subprocess here is the Python interpreter itself.
"""

from __future__ import annotations

from contextlib import redirect_stderr
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

from ocx import config, failover_cooldown as fc
from ocx.harnesses import HarnessSpec
from ocx.schema import OcxConfig
from ocx.workspace_profiles import WorkspaceProfile, activate_workspace_profile
from tests._isolation import IsolatedTestCase

T0 = datetime(2030, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
SRC = Path(fc.__file__).resolve().parents[1]


def spec(name: str, family: str, provider: str = "", executable: str | None = None) -> HarnessSpec:
    return HarnessSpec(
        name=name, family=family, executable=executable or f"{name}-bin", default_model="m",
        herdr_kind=name, model_provider=provider,
    )


def registry(*specs: HarnessSpec) -> dict[str, HarnessSpec]:
    return {item.name: item for item in specs}


def everything(_name: str) -> bool:
    return True


class CooldownCase(IsolatedTestCase):
    def setUp(self) -> None:
        self.path = self.isolation.root / "cooldowns" / "store.json"

    def stderr_of(self, call):
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            result = call()
        return result, buffer.getvalue()


class OneKeyTests(CooldownCase):
    """Audit condition 1: the key never moves when a model is passed or omitted."""

    def assert_one_bucket(self, reg, name: str, model: str, expected_key: str) -> None:
        self.assertEqual(fc.cooldown_family_for_harness(name, registry=reg), expected_key)
        self.assertEqual(fc.cooldown_family_for_harness(name, model=model, registry=reg), expected_key)
        # record WITH a model, look up WITHOUT one
        fc.record_quota_cooldown(name, model=model, registry=reg, path=self.path, now=T0)
        self.assertIsNotNone(fc.is_harness_cooling_down(name, registry=reg, path=self.path, now=T0))
        fc.clear_cooldown(path=self.path, now=T0)
        self.assertIsNone(fc.is_harness_cooling_down(name, model=model, registry=reg, path=self.path, now=T0))
        # record WITHOUT a model, look up WITH one
        fc.record_quota_cooldown(name, registry=reg, path=self.path, now=T0)
        self.assertIsNotNone(fc.is_harness_cooling_down(name, model=model, registry=reg, path=self.path, now=T0))
        self.assertEqual(set(fc.load_active_cooldowns(path=self.path, now=T0)), {expected_key})
        fc.clear_cooldown(path=self.path, now=T0)

    def test_pinned_harness(self) -> None:
        reg = registry(spec("tool-a", "fam-a", "prov-a"))
        self.assert_one_bucket(reg, "tool-a", "some-other-model", "prov-a")

    def test_multi_provider_harness_ignores_the_foreign_model(self) -> None:
        reg = registry(spec("tool-m", "fam-m", "unknown"))
        self.assert_one_bucket(reg, "tool-m", "foreign/vendor-model-9", "fam-m")

    def test_local_provider_falls_back_to_family(self) -> None:
        reg = registry(spec("tool-l", "fam-l", "local"))
        self.assert_one_bucket(reg, "tool-l", "m", "fam-l")

    def test_custom_harnesses_sharing_a_provider_share_one_bucket(self) -> None:
        reg = registry(spec("tool-c1", "fam-1", "prov-c"), spec("tool-c2", "fam-2", "prov-c"))
        self.assert_one_bucket(reg, "tool-c1", "x", "prov-c")
        fc.record_quota_cooldown("tool-c1", model="x", registry=reg, path=self.path, now=T0)
        self.assertIsNotNone(fc.is_harness_cooling_down("tool-c2", registry=reg, path=self.path, now=T0))

    def test_custom_config_harnesses_share_a_family_key(self) -> None:
        custom = {
            "tool-a": {"family": "fam-c", "executable": "tool-a-bin", "default_model": "m", "model_provider": "unknown"},
            "tool-b": {"family": "fam-c", "executable": "tool-b-bin", "default_model": "m"},
        }
        self.assertEqual(fc.cooldown_family_for_harness("tool-a", custom=custom), "fam-c")
        self.assertEqual(fc.cooldown_family_for_harness("tool-a", model="zzz", custom=custom), "fam-c")
        fc.record_quota_cooldown("tool-a", model="zzz", custom=custom, path=self.path, now=T0)
        self.assertIsNotNone(fc.is_harness_cooling_down("tool-b", custom=custom, path=self.path, now=T0))

    def test_alias_and_case_resolve_to_the_same_key(self) -> None:
        aliased = HarnessSpec(name="tool-a", family="fam-a", executable="x", default_model="m", herdr_kind="a",
                              aliases=("ta",), model_provider="prov-a")
        reg = registry(aliased)
        self.assertEqual(fc.cooldown_family_for_harness("TA", registry=reg), "prov-a")

    def test_unregistered_name_is_its_own_key(self) -> None:
        self.assertEqual(fc.cooldown_family_for_harness("  Mystery ", registry={}), "mystery")
        self.assertEqual(fc.cooldown_family_for_harness("mystery", model="m", registry={}), "mystery")


class VendorNeutralTests(CooldownCase):
    """Audit condition 2: a well-known name registered under another provider follows the registry."""

    ZED = registry(
        spec("claude", "family-z", "provider-z", "claude-z-bin"),
        spec("codex", "family-y", "provider-y", "codex-y-bin"),
        spec("beta", "fam-b", "prov-b"),
    )

    def test_key_record_lookup_follow_the_synthetic_registry(self) -> None:
        self.assertEqual(fc.cooldown_family_for_harness("claude", registry=self.ZED), "provider-z")
        entry = fc.record_quota_cooldown("claude", registry=self.ZED, path=self.path, now=T0)
        self.assertEqual(entry.family, "provider-z")
        self.assertIsNotNone(fc.is_harness_cooling_down("claude", registry=self.ZED, path=self.path, now=T0))
        self.assertIsNone(fc.is_harness_cooling_down("codex", registry=self.ZED, path=self.path, now=T0))
        self.assertEqual(fc.cooling_down_families(path=self.path, now=T0), {"provider-z"})

    def test_chain_and_selection_follow_the_synthetic_registry(self) -> None:
        shared = registry(spec("claude", "f", "provider-z"), spec("codex", "g", "provider-z"), spec("beta", "h", "prov-b"))
        self.assertEqual(fc.derive_failover_chain("claude", registry=shared, available_fn=everything), ("beta",))
        self.assertEqual(
            fc.derive_failover_chain("claude", registry=self.ZED, available_fn=everything), ("codex", "beta"))
        self.assertEqual(
            fc.select_healthy_failover("claude", ["codex", "beta"], registry=shared, available_fn=everything), "beta")
        self.assertEqual(
            fc.select_healthy_failover("claude", ["codex", "beta"], registry=self.ZED, available_fn=everything), "codex")
        self.assertEqual(fc.select_healthy_failover(
            "claude", ["codex", "beta"], cooling_down=["codex"], registry=self.ZED, available_fn=everything), "beta")

    def test_module_source_has_no_vendor_names_or_order_tables(self) -> None:
        source = Path(fc.__file__).read_text(encoding="utf-8")
        code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
        for token in ("claude", "codex", "gemini", "agy", "anthropic", "openai", "google", "openrouter",
                      "ollama", "aider", "opencode", "goose", "mistral", "deepseek"):
            self.assertIsNone(re.search(rf"\b{token}\b", code, re.IGNORECASE), token)
        for forbidden in ("_VENDOR_FAMILIES", "executor_vendor_family", "loop_engine", "BUILTIN_HARNESS_SPECS"):
            self.assertNotIn(forbidden, source)


class ChainTests(CooldownCase):
    REG = registry(
        spec("alpha", "fam-a", "prov-a"), spec("beta", "fam-b", "prov-b"),
        spec("gamma", "fam-g", "prov-g"), spec("alpha_alt", "fam-x", "prov-a"),
    )

    def chain(self, current="alpha", **kw):
        kw.setdefault("available_fn", everything)
        return fc.derive_failover_chain(current, registry=self.REG, **kw)

    def test_registry_order_minus_failing_family(self) -> None:
        self.assertEqual(self.chain(), ("beta", "gamma"))
        self.assertEqual(self.chain(enabled_harnesses=["gamma", "alpha_alt", "beta", "alpha"]), ("gamma", "beta"))

    def test_reviewer_goes_last_on_the_derived_chain(self) -> None:
        self.assertEqual(self.chain(reviewer_harness="beta"), ("gamma", "beta"))
        self.assertEqual(self.chain(reviewer_harness="gamma"), ("beta", "gamma"))

    def test_reviewer_family_goes_last_and_a_lone_candidate_stays(self) -> None:
        reg = registry(spec("a", "fa", "pa"), spec("b1", "f1", "pb"), spec("b2", "f2", "pb"), spec("c", "fc", "pc"))
        self.assertEqual(fc.derive_failover_chain(
            "a", registry=reg, reviewer_harness="b1", available_fn=everything), ("c", "b1", "b2"))
        only = registry(spec("a", "fa", "pa"), spec("b", "fb", "pb"))
        self.assertEqual(fc.derive_failover_chain(
            "a", registry=only, reviewer_harness="b", available_fn=everything), ("b",))

    def test_configured_chain_wins_verbatim(self) -> None:
        self.assertEqual(self.chain(configured_chain=["gamma", "beta"], reviewer_harness="gamma"), ("gamma", "beta"))
        self.assertEqual(
            self.chain(configured_chain=["gamma", " ", "alpha", "alpha_alt", "gamma", "beta", ""]),
            ("gamma", "beta"))

    def test_unavailable_harnesses_are_skipped_without_wasting_a_slot(self) -> None:
        installed = {"gamma", "alpha_alt"}
        self.assertEqual(self.chain(available_fn=installed.__contains__), ("gamma",))
        self.assertEqual(self.chain(configured_chain=["beta", "gamma"], available_fn=installed.__contains__), ("gamma",))
        self.assertEqual(self.chain(available_fn=lambda _n: False), ())
        self.assertEqual(self.chain(configured_chain=["beta"], available_fn=lambda _n: False), ())

    def test_default_availability_checks_the_registered_executable(self) -> None:
        with tempfile.TemporaryDirectory() as bin_dir:
            exe = Path(bin_dir) / "gamma-bin"
            exe.write_text("#!/bin/sh\n", encoding="utf-8")
            exe.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": bin_dir}):
                self.assertEqual(fc.derive_failover_chain("alpha", registry=self.REG), ("gamma",))
                self.assertEqual(fc.derive_failover_chain("alpha", configured_chain=["beta", "ghost", "gamma"],
                                                          registry=self.REG), ("gamma",))
            with mock.patch.dict(os.environ, {"PATH": ""}):
                self.assertEqual(fc.derive_failover_chain("alpha", registry=self.REG), ())

    def test_unknown_names_fail_closed_unless_an_injected_function_admits_them(self) -> None:
        with mock.patch.dict(os.environ, {"PATH": ""}):
            self.assertEqual(fc.derive_failover_chain("alpha", configured_chain=["ghost"], registry=self.REG), ())
        self.assertEqual(fc.derive_failover_chain(
            "alpha", configured_chain=["ghost"], registry=self.REG, available_fn=everything), ("ghost",))

    def test_select_healthy_failover(self) -> None:
        pick = lambda **kw: fc.select_healthy_failover(  # noqa: E731
            "alpha", ["alpha_alt", "beta", "gamma"], registry=self.REG, available_fn=kw.pop("available_fn", everything), **kw)
        self.assertEqual(pick(), "beta")
        self.assertEqual(pick(tried_executors=["beta"]), "gamma")
        self.assertEqual(pick(cooling_down=["beta"]), "gamma")
        self.assertEqual(pick(cooling_down=["prov-b"]), "gamma")  # a family key works too
        self.assertEqual(pick(cooling_down=["beta"], tried_executors=["gamma"]), None)
        self.assertEqual(pick(available_fn=lambda n: n == "gamma"), "gamma")
        self.assertIsNone(pick(available_fn=lambda _n: False))
        self.assertIsNone(fc.select_healthy_failover("alpha", [], registry=self.REG, available_fn=everything))

    def test_select_uses_the_store_families_end_to_end(self) -> None:
        fc.record_quota_cooldown("alpha", registry=self.REG, path=self.path, now=T0)
        fc.record_quota_cooldown("beta", registry=self.REG, path=self.path, now=T0)
        cooling = fc.cooling_down_executors(path=self.path, now=T0)
        self.assertEqual(fc.select_healthy_failover(
            "alpha", ["alpha_alt", "beta", "gamma"], cooling_down=cooling, registry=self.REG, available_fn=everything),
            "gamma")


class ManualMarkTests(CooldownCase):
    REG = registry(spec("tool-a", "fam-a", "prov-a"), spec("tool-b", "fam-b", "prov-b"))

    def test_any_reason_and_positive_ttl_are_accepted(self) -> None:
        for reason in ("manual_mark", "quota_exceeded", "anything else"):
            entry = fc.record_quota_cooldown("tool-a", reason=reason, ttl_sec=90, registry=self.REG,
                                             path=self.path, now=T0)
            self.assertEqual(entry.reason, reason)
            self.assertEqual(entry.expires_at, (T0 + timedelta(seconds=90)).isoformat())

    def test_bad_arguments_are_refused_and_write_nothing(self) -> None:
        for kw in ({"reason": ""}, {"reason": "  "}, {"ttl_sec": 0}, {"ttl_sec": -5}, {"ttl_sec": True},
                   {"ttl_sec": 1.5}, {"ttl_sec": "60"}, {"source": "robot"}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                fc.record_quota_cooldown("tool-a", registry=self.REG, path=self.path, now=T0, **kw)
        with self.assertRaises(ValueError):
            fc.record_quota_cooldown("  ", registry=self.REG, path=self.path, now=T0)
        self.assertFalse(self.path.exists())

    def test_clear_one_family_by_harness_or_family_key_then_all(self) -> None:
        for name in ("tool-a", "tool-b"):
            fc.record_quota_cooldown(name, registry=self.REG, path=self.path, now=T0)
        self.assertTrue(fc.clear_cooldown("tool-a", registry=self.REG, path=self.path, now=T0))
        self.assertEqual(fc.cooling_down_families(path=self.path, now=T0), {"prov-b"})
        self.assertTrue(fc.clear_cooldown("prov-b", registry=self.REG, path=self.path, now=T0))
        self.assertFalse(fc.clear_cooldown("prov-b", registry=self.REG, path=self.path, now=T0))
        for name in ("tool-a", "tool-b"):
            fc.record_quota_cooldown(name, registry=self.REG, path=self.path, now=T0)
        self.assertTrue(fc.clear_cooldown(path=self.path, now=T0))
        self.assertEqual(fc.load_active_cooldowns(path=self.path, now=T0), {})
        self.assertFalse(fc.clear_cooldown(path=self.path, now=T0))

    def test_source_defaults_to_automatic_and_a_manual_mark_behaves_like_any_entry(self) -> None:
        auto = fc.record_quota_cooldown("tool-b", registry=self.REG, path=self.path, now=T0)
        self.assertEqual(auto.source, "automatic")
        manual = fc.record_quota_cooldown(
            "tool-a", reason="manual_mark", source="manual", ttl_sec=600, registry=self.REG, path=self.path, now=T0)
        self.assertEqual(manual.source, "manual")
        # stored in JSON and listed back
        stored = json.loads(self.path.read_text(encoding="utf-8"))["cooldowns"]
        self.assertEqual(stored["prov-a"]["source"], "manual")
        self.assertEqual(stored["prov-b"]["source"], "automatic")
        listed = fc.load_active_cooldowns(path=self.path, now=T0)
        self.assertEqual({f: e.source for f, e in listed.items()}, {"prov-a": "manual", "prov-b": "automatic"})
        self.assertEqual(listed["prov-a"], manual)
        # skipped by every reader
        entry = fc.is_harness_cooling_down("tool-a", registry=self.REG, path=self.path, now=T0)
        self.assertEqual((entry.source, entry.reason), ("manual", "manual_mark"))
        self.assertEqual(fc.cooling_down_executors(path=self.path, now=T0), ["tool-a", "tool-b"])
        self.assertIsNone(fc.select_healthy_failover(
            "tool-x", ["tool-a", "tool-b"], cooling_down=fc.cooling_down_executors(path=self.path, now=T0),
            registry=self.REG, available_fn=everything))
        # expires on the injected clock (the automatic entry outlives it)
        later = T0 + timedelta(seconds=600)
        self.assertIsNone(fc.is_harness_cooling_down("tool-a", registry=self.REG, path=self.path, now=later))
        self.assertEqual(fc.cooling_down_executors(path=self.path, now=later), ["tool-b"])
        self.assertEqual(fc.select_healthy_failover(
            "tool-x", ["tool-a", "tool-b"], cooling_down=fc.cooling_down_executors(path=self.path, now=later),
            registry=self.REG, available_fn=everything), "tool-a")
        # clears like any other entry
        fc.record_quota_cooldown("tool-a", reason="manual_mark", source="manual", registry=self.REG,
                                 path=self.path, now=T0)
        self.assertTrue(fc.clear_cooldown("tool-a", registry=self.REG, path=self.path, now=T0))
        self.assertIsNone(fc.is_harness_cooling_down("tool-a", registry=self.REG, path=self.path, now=T0))
        self.assertEqual(fc.cooling_down_executors(path=self.path, now=T0), ["tool-b"])

    def test_an_old_file_without_source_loads_as_automatic(self) -> None:
        self.path.parent.mkdir(parents=True)
        entry = {"executor": "tool-a", "reason": "quota_exceeded", "recorded_at": T0.isoformat(),
                 "expires_at": (T0 + timedelta(seconds=60)).isoformat()}
        self.path.write_text(json.dumps({"version": 1, "cooldowns": {
            "prov-a": entry, "prov-b": {**entry, "source": "bogus"}, "prov-c": {**entry, "source": "manual"}}}),
            encoding="utf-8")
        loaded = fc.load_active_cooldowns(path=self.path, now=T0)
        self.assertEqual({f: e.source for f, e in loaded.items()},
                         {"prov-a": "automatic", "prov-b": "automatic", "prov-c": "manual"})


class LifecycleTests(CooldownCase):
    REG = registry(spec("tool-a", "fam-a", "prov-a"), spec("tool-b", "fam-b", "prov-b"))

    def test_default_ttl_and_expiry_on_the_injected_clock(self) -> None:
        self.assertEqual(fc.DEFAULT_FAILOVER_COOLDOWN_SEC, 1800)
        entry = fc.record_quota_cooldown("tool-a", error_excerpt="  rate\n limit   hit ", registry=self.REG,
                                         path=self.path, now=T0)
        self.assertEqual(entry.expires_at, (T0 + timedelta(minutes=30)).isoformat())
        self.assertEqual((entry.executor, entry.family, entry.reason), ("tool-a", "prov-a", "quota_exceeded"))
        self.assertEqual(entry.error_excerpt, "rate limit hit")
        self.assertEqual(fc.cooling_down_executors(path=self.path, now=T0 + timedelta(seconds=1799)), ["tool-a"])
        self.assertEqual(fc.cooling_down_executors(path=self.path, now=T0 + timedelta(seconds=1800)), [])
        self.assertEqual(fc.cooling_down_families(path=self.path, now=T0 + timedelta(hours=2)), set())

    def test_excerpt_is_capped(self) -> None:
        entry = fc.record_quota_cooldown("tool-a", error_excerpt="x" * 5000, registry=self.REG, path=self.path, now=T0)
        self.assertEqual(len(entry.error_excerpt), 300)

    def test_naive_clock_is_read_as_utc(self) -> None:
        entry = fc.record_quota_cooldown("tool-a", registry=self.REG, path=self.path, now=T0.replace(tzinfo=None))
        self.assertEqual(entry.recorded_at, T0.isoformat())

    def test_earliest_expiry_and_expired_entries_are_pruned_on_write(self) -> None:
        self.assertIsNone(fc.earliest_cooldown_expiry(path=self.path, now=T0))
        fc.record_quota_cooldown("tool-a", ttl_sec=100, registry=self.REG, path=self.path, now=T0)
        fc.record_quota_cooldown("tool-b", ttl_sec=50, registry=self.REG, path=self.path, now=T0)
        self.assertEqual(fc.earliest_cooldown_expiry(path=self.path, now=T0), (T0 + timedelta(seconds=50)).isoformat())
        later = T0 + timedelta(seconds=60)
        self.assertEqual(fc.earliest_cooldown_expiry(path=self.path, now=later), (T0 + timedelta(seconds=100)).isoformat())
        fc.record_quota_cooldown("tool-b", ttl_sec=500, registry=self.REG, path=self.path, now=later)
        self.assertEqual(set(json.loads(self.path.read_text(encoding="utf-8"))["cooldowns"]), {"prov-a", "prov-b"})
        fc.record_quota_cooldown("tool-b", ttl_sec=500, registry=self.REG, path=self.path, now=T0 + timedelta(seconds=200))
        self.assertEqual(set(json.loads(self.path.read_text(encoding="utf-8"))["cooldowns"]), {"prov-b"})

    def test_missing_file_is_empty_and_silent(self) -> None:
        result, err = self.stderr_of(lambda: fc.load_active_cooldowns(path=self.path, now=T0))
        self.assertEqual((result, err), ({}, ""))

    def test_corrupt_json_fails_open_with_one_warning_and_heals_on_write(self) -> None:
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{not json", encoding="utf-8")
        result, err = self.stderr_of(lambda: fc.load_active_cooldowns(path=self.path, now=T0))
        self.assertEqual(result, {})
        self.assertEqual(err.count("not valid JSON"), 1)
        self.assertIsNone(fc.is_harness_cooling_down("tool-a", registry=self.REG, path=self.path, now=T0))
        _, _ = self.stderr_of(lambda: fc.record_quota_cooldown("tool-a", registry=self.REG, path=self.path, now=T0))
        self.assertEqual(fc.cooling_down_executors(path=self.path, now=T0), ["tool-a"])

    def test_wrong_shape_and_bad_entries_fail_open(self) -> None:
        self.path.parent.mkdir(parents=True)
        for payload in ("[]", '{"cooldowns": []}', '"text"', ""):
            self.path.write_text(payload, encoding="utf-8")
            result, _ = self.stderr_of(lambda: fc.load_active_cooldowns(path=self.path, now=T0))
            self.assertEqual(result, {}, payload)
        good = {"executor": "t", "reason": "r", "recorded_at": T0.isoformat(),
                "expires_at": (T0 + timedelta(seconds=9)).isoformat()}
        self.path.write_text(json.dumps({"cooldowns": {
            "ok": good, "no-time": {**good, "expires_at": "garbage"}, "not-a-dict": 3, "bad-type": {**good, "reason": 7}}}),
            encoding="utf-8")
        self.assertEqual(set(fc.load_active_cooldowns(path=self.path, now=T0)), {"ok"})

    def test_unreadable_path_fails_open(self) -> None:
        self.path.mkdir(parents=True)  # a directory where the file should be
        result, err = self.stderr_of(lambda: fc.load_active_cooldowns(path=self.path, now=T0))
        self.assertEqual(result, {})
        self.assertIn("cannot read", err)

    def test_a_failed_write_warns_and_still_returns_the_entry(self) -> None:
        blocker = self.isolation.root / "blocker"
        blocker.write_text("file, not a directory", encoding="utf-8")
        entry, err = self.stderr_of(lambda: fc.record_quota_cooldown(
            "tool-a", registry=self.REG, path=blocker / "x.json", now=T0))
        self.assertEqual(entry.family, "prov-a")
        self.assertIn("cannot write", err)
        cleared, err = self.stderr_of(lambda: fc.clear_cooldown(path=blocker / "x.json", now=T0))
        self.assertFalse(cleared)
        self.assertIn("cannot write", err)

    def test_no_temp_files_are_left_behind(self) -> None:
        fc.record_quota_cooldown("tool-a", registry=self.REG, path=self.path, now=T0)
        fc.clear_cooldown(path=self.path, now=T0)
        self.assertEqual(sorted(p.name for p in self.path.parent.iterdir()), ["store.json", "store.json.lock"])


class ConcurrencyTests(CooldownCase):
    def test_two_threads_two_families_keep_both(self) -> None:
        reg = registry(*(spec(f"t{i}", f"f{i}", f"p{i}") for i in range(40)))
        barrier = threading.Barrier(2)

        def worker(offset: int) -> None:
            barrier.wait()
            for i in range(offset, 40, 2):
                fc.record_quota_cooldown(f"t{i}", registry=reg, path=self.path, now=T0)

        threads = [threading.Thread(target=worker, args=(n,)) for n in (0, 1)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(fc.cooling_down_families(path=self.path, now=T0), {f"p{i}" for i in range(40)})

    def test_two_processes_keep_both(self) -> None:
        code = (
            "import sys; from datetime import datetime, timezone; from pathlib import Path; "
            "from ocx import failover_cooldown as fc; "
            "base = int(sys.argv[2]); "
            "[fc.record_quota_cooldown(f'n{base + i}', registry={}, path=Path(sys.argv[1]), "
            "now=datetime(2030, 1, 1, 12, tzinfo=timezone.utc)) for i in range(0, 20, 2)]"
        )
        env = {"PYTHONPATH": str(SRC), "PATH": os.environ.get("PATH", ""), "HOME": str(self.isolation.root / "home")}
        procs = [subprocess.Popen([sys.executable, "-B", "-c", code, str(self.path), str(n)], env=env,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for n in (0, 1)]
        outputs = [p.communicate(timeout=60)[0] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0, 0], outputs)
        self.assertEqual(fc.cooling_down_families(path=self.path, now=T0), {f"n{i}" for i in range(20)})

    def test_without_fcntl_the_atomic_replace_alone_still_works(self) -> None:
        reg = registry(spec("tool-a", "fa", "pa"), spec("tool-b", "fb", "pb"))
        with mock.patch.object(fc, "fcntl", None):
            threads = [threading.Thread(target=fc.record_quota_cooldown, args=(n,),
                                        kwargs={"registry": reg, "path": self.path, "now": T0})
                       for n in ("tool-a", "tool-b")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            self.assertEqual(fc.cooling_down_families(path=self.path, now=T0), {"pa", "pb"})
            self.assertTrue(fc.clear_cooldown("tool-a", registry=reg, path=self.path, now=T0))
        self.assertFalse((self.path.parent / "store.json.lock").exists())
        self.assertEqual(fc.cooling_down_families(path=self.path, now=T0), {"pb"})


class PathTests(CooldownCase):
    def test_default_path_lives_under_the_per_test_root(self) -> None:
        path = fc.default_cooldown_path()
        self.assertEqual(path.name, "failover-cooldowns.json")
        self.assertTrue(path.is_relative_to(self.isolation.root), path)
        self.assertEqual(path.parent, self.isolation.root / "home" / ".cache" / "ocx")

    def test_store_calls_without_a_path_use_the_default_path(self) -> None:
        reg = registry(spec("tool-a", "fa", "pa"))
        fc.record_quota_cooldown("tool-a", registry=reg, now=T0)
        self.assertTrue(fc.default_cooldown_path().is_file())
        self.assertEqual(fc.cooling_down_executors(now=T0), ["tool-a"])
        self.assertTrue(fc.clear_cooldown("tool-a", registry=reg, now=T0))

    def test_follows_the_active_override_path_setting(self) -> None:
        target = self.isolation.root / "elsewhere" / "override.json"
        self.isolation.set_env(OCX_ACTIVE_OVERRIDE_PATH=str(target))
        self.assertEqual(fc.default_cooldown_path(), target.with_name("failover-cooldowns.json"))

    def test_follows_the_active_workspace_profile(self) -> None:
        home = self.isolation.root / "profile-home"
        profile = WorkspaceProfile(
            name="personal", match_paths=(), config_path=home / "config.json", models_path=home / "models.toml",
            db_path=home / "pitloop.db", state_path=home / "state.json", diagnostics_path=home / "d.jsonl",
            override_path=home / "cache" / "active-override.json")
        with activate_workspace_profile(profile):
            self.assertEqual(fc.default_cooldown_path(), home / "cache" / "failover-cooldowns.json")
            self.isolation.set_env(OCX_FAILOVER_COOLDOWN_PATH=str(self.isolation.root / "explicit.json"))
            self.assertEqual(fc.default_cooldown_path(), self.isolation.root / "explicit.json")

    def test_setting_is_registered_as_a_path(self) -> None:
        self.assertEqual(config.SETTINGS["FAILOVER_COOLDOWN_PATH"], "path")

    def test_new_name_wins_silently_and_legacy_name_warns_once(self) -> None:
        explicit = self.isolation.root / "new.json"
        self.isolation.set_env(PITLOOP_FAILOVER_COOLDOWN_PATH=str(explicit))
        config.reset_legacy_setting_warnings()
        path, err = self.stderr_of(fc.default_cooldown_path)
        self.assertEqual((path, err), (explicit, ""))
        os.environ.pop("PITLOOP_FAILOVER_COOLDOWN_PATH")
        legacy = self.isolation.root / "legacy.json"
        self.isolation.set_env(OCX_FAILOVER_COOLDOWN_PATH=str(legacy))
        config.reset_legacy_setting_warnings()
        path, err = self.stderr_of(fc.default_cooldown_path)
        self.assertEqual(path, legacy)
        self.assertEqual(err.count("OCX_FAILOVER_COOLDOWN_PATH is deprecated"), 1)
        self.assertNotIn(str(legacy), err)

    def test_conflicting_names_are_refused(self) -> None:
        self.isolation.set_env(PITLOOP_FAILOVER_COOLDOWN_PATH=str(self.isolation.root / "a.json"),
                               OCX_FAILOVER_COOLDOWN_PATH=str(self.isolation.root / "b.json"))
        with self.assertRaises(config.SettingConflictError) as caught:
            fc.default_cooldown_path()
        self.assertNotIn(str(self.isolation.root), str(caught.exception))
        with self.assertRaises(config.SettingConflictError):
            config.check_settings()
        self.isolation.set_env(OCX_FAILOVER_COOLDOWN_PATH=str(self.isolation.root / "a.json"))
        config.check_settings()
        self.assertEqual(fc.default_cooldown_path(), self.isolation.root / "a.json")

    def test_both_names_travel_to_workers(self) -> None:
        env = config.worker_setting_env({"PITLOOP_FAILOVER_COOLDOWN_PATH": "/x/c.json"})
        self.assertEqual(env["OCX_FAILOVER_COOLDOWN_PATH"], "/x/c.json")


class ConfigTests(IsolatedTestCase):
    def parse(self, **defaults):
        return config._parse_config({"defaults": defaults})

    def test_defaults(self) -> None:
        cfg = config._parse_config({})
        self.assertEqual((cfg.default_failover_executors, cfg.default_failover_cooldown_sec), ((), 1800))
        self.assertNotIn("failover_executors", OcxConfig().to_dict()["defaults"])
        self.assertNotIn("failover_cooldown_sec", OcxConfig().to_dict()["defaults"])

    def test_round_trip_through_save_and_load(self) -> None:
        cfg = self.parse(failover_executors=["codex", "claude", "codex"], failover_cooldown_sec=60)
        self.assertEqual(cfg.default_failover_executors, ("codex", "claude"))
        self.assertEqual(cfg.default_failover_cooldown_sec, 60)
        defaults = cfg.to_dict()["defaults"]
        self.assertEqual((defaults["failover_executors"], defaults["failover_cooldown_sec"]), (["codex", "claude"], 60))
        path = self.isolation.root / "cfg.json"
        config.save_config(cfg, path)
        again = config.load_config(path)
        self.assertEqual((again.default_failover_executors, again.default_failover_cooldown_sec),
                         (("codex", "claude"), 60))

    def test_default_values_are_not_written(self) -> None:
        path = self.isolation.root / "cfg.json"
        config.save_config(self.parse(failover_cooldown_sec=1800, failover_executors=[]), path)
        written = json.loads(path.read_text(encoding="utf-8"))["defaults"]
        self.assertNotIn("failover_executors", written)
        self.assertNotIn("failover_cooldown_sec", written)

    def test_custom_harness_is_accepted_as_a_failover_executor(self) -> None:
        custom = {"tool-a": {"family": "fam-a", "executable": "tool-a-bin", "default_model": "m"}}
        cfg = config._parse_config({"harnesses": custom, "defaults": {"failover_executors": ["tool-a"]}})
        self.assertEqual(cfg.default_failover_executors, ("tool-a",))
        with self.assertRaises(ValueError):
            self.parse(failover_executors=["tool-a"])  # not registered without the custom block

    def test_bad_values_are_refused(self) -> None:
        for defaults in (
            {"failover_executors": "codex"}, {"failover_executors": {"a": 1}}, {"failover_executors": None},
            {"failover_executors": ["no-such-harness"]}, {"failover_executors": [""]},
            {"failover_executors": ["  "]}, {"failover_executors": [3]}, {"failover_executors": [None]},
            {"failover_cooldown_sec": 0}, {"failover_cooldown_sec": -1}, {"failover_cooldown_sec": True},
            {"failover_cooldown_sec": 1.5}, {"failover_cooldown_sec": "60"}, {"failover_cooldown_sec": None},
        ):
            with self.subTest(defaults=defaults), self.assertRaises(ValueError):
                self.parse(**defaults)

    def test_unknown_defaults_key_is_still_refused(self) -> None:
        with self.assertRaises(ValueError):
            self.parse(failover_mode="auto")


if __name__ == "__main__":
    unittest.main()
