"""Packet 1a: capability-based model compatibility, state-returning override loader, and the
single role-override resolver. Model names are fixtures only."""

from __future__ import annotations

import ast
import builtins
import contextlib
import inspect
import io
import json
import os
from pathlib import Path
import tempfile
import textwrap
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from ocx import active_override, harnesses
from ocx.active_override import (
    OVERRIDE_LOAD_STATES,
    PROBLEM_LOAD_STATES,
    ActiveOverride,
    OverrideInspection,
    RoleOverrideDecision,
    build_override_from_args,
    inspect_active_override,
    load_active_override,
    resolve_role_override,
    warn_override_problem,
)
from ocx.harnesses import model_compatible_with_harness

NOW = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)

CUSTOM = {
    "aider": {"bundled": True},
    "custom_pinned": {
        "family": "custompin", "executable": "custompin", "default_model": "gpt-5", "model_provider": "openai",
    },
    "custom_unpinned": {
        "family": "customfree", "executable": "customfree", "default_model": "mystery-model", "model_provider": "",
    },
    "custom_local": {
        "family": "customlocal", "executable": "customlocal", "default_model": "mystery-model",
        "provider_host": "local",
    },
}


class HermeticCase(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "models.toml").write_text("", encoding="utf-8")
        (self.root / "config.json").write_text("{}\n", encoding="utf-8")
        env = mock.patch.dict(os.environ, {
            "HOME": str(self.root),
            "XDG_CONFIG_HOME": str(self.root / "cfg"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "OCX_MODELS_PATH": str(self.root / "models.toml"),
            "OCX_CONFIG_PATH": str(self.root / "config.json"),
            "OCX_ACTIVE_OVERRIDE_PATH": str(self.root / "active-override.json"),
            "OCX_DISABLE_PLANNER_NOTIFY": "1",
        })
        env.start()
        self.addCleanup(env.stop)
        for name in ("PITLOOP_PROFILE", "PITLOOP_HARNESS_DIR"):
            popped = mock.patch.dict(os.environ)
            popped.start()
            self.addCleanup(popped.stop)
            os.environ.pop(name, None)


# --------------------------------------------------------------------------------------
# model_compatible_with_harness
# --------------------------------------------------------------------------------------
class ModelCompatibilityTests(HermeticCase):
    def test_contract_table(self) -> None:
        rows = [
            # (target, model, custom, expected, why)
            ("codex", "claude-opus-5-5", None, False, "#255 B1 foreign model on pinned harness"),
            ("claude", "gpt-6.1-sol", None, False, "#255 B1 foreign model on pinned harness"),
            ("claude", "flash", None, False, "foreign alias on pinned harness"),
            ("claude", "hydrogen", None, False, "foreign alias on pinned harness"),
            ("codex", "sonnet", None, False, "foreign alias on pinned harness"),
            ("gemini", "gemini-2.5-flash", None, True, "own model"),
            ("gemini", "hydrogen", None, True, "sibling alias shares the pinned provider"),
            ("gemini", "gemini-4-hydrogen-high", None, True, "sibling model shares the pinned provider"),
            ("agy", "gemini-2.5-flash", None, True, "sibling model shares the pinned provider"),
            ("agy", "flash", None, True, "own alias"),
            ("claude", "sonnet", None, True, "own alias"),
            ("claude", "SONNET", None, True, "case-insensitive alias"),
            ("claude", "  claude-opus-5-5  ", None, True, "whitespace is stripped"),
            ("claude", "standard", None, True, "profile name"),
            ("codex", "frontier", None, True, "profile name"),
            ("codex", "gpt-6.1-sol", None, True, "default model"),
            ("claude", "mystery-model", None, True, "unmapped model stays unrestricted"),
            ("claude", "openai/my-endpoint", None, True, "route prefix proves nothing"),
            ("claude", None, None, True, "no model"),
            ("claude", "", None, True, "blank model"),
            ("claude", "   ", None, True, "blank model"),
            ("claude", "auto", None, True, "auto"),
            ("claude", "AUTO", None, True, "auto"),
            ("not-a-harness", "claude-opus-5-5", None, True, "unregistered harness"),
            ("aider", "gpt-5", {"aider": {"bundled": True}}, True, "multi-provider"),
            ("aider", "claude-opus-5-5", {"aider": {"bundled": True}}, True, "multi-provider"),
            ("custom_pinned", "claude-sonnet-5-5", CUSTOM, False, "custom pinned, foreign model"),
            ("custom_pinned", "flash", CUSTOM, False, "custom pinned, foreign alias"),
            ("custom_pinned", "gpt-5", CUSTOM, True, "custom pinned, own model"),
            ("custom_pinned", "mystery-model", CUSTOM, True, "custom pinned, unmapped model"),
            ("custom_unpinned", "claude-sonnet-5-5", CUSTOM, True, "custom unpinned"),
            ("custom_local", "claude-sonnet-5-5", CUSTOM, True, "custom local host"),
        ]
        for target, model, custom, expected, why in rows:
            with self.subTest(target=target, model=model, why=why):
                self.assertIs(model_compatible_with_harness(target, model, custom=custom), expected)

    def test_custom_pinned_alias_owned_by_another_pinned_spec_is_foreign(self) -> None:
        custom = {
            "pin_a": {"family": "a", "executable": "a", "default_model": "a-1", "model_provider": "openai"},
            "pin_b": {"family": "b", "executable": "b", "default_model": "b-1", "model_provider": "anthropic"},
        }
        # Unique alias keys of another pinned spec prove that spec's provider.
        spec_b = harnesses.build_registry(custom)["pin_b"]
        with_alias = {
            **custom,
            "pin_b": harnesses.replace(spec_b, alias_models={"zeta": "b-zeta"}),
        }
        self.assertFalse(model_compatible_with_harness("pin_a", "zeta", custom=with_alias))
        self.assertTrue(model_compatible_with_harness("pin_b", "zeta", custom=with_alias))
        self.assertTrue(model_compatible_with_harness("pin_a", "unmapped-thing", custom=with_alias))

    def test_ambiguous_alias_across_providers_proves_nothing(self) -> None:
        custom = {
            "pin_a": {"family": "a", "executable": "a", "default_model": "a-1", "model_provider": "openai"},
            "pin_b": {"family": "b", "executable": "b", "default_model": "b-1", "model_provider": "anthropic"},
            "pin_c": {"family": "c", "executable": "c", "default_model": "c-1", "model_provider": "google"},
        }
        registry = harnesses.build_registry(custom)
        shared = {
            "pin_a": registry["pin_a"],
            "pin_b": harnesses.replace(registry["pin_b"], alias_models={"twin": "b-twin"}),
            "pin_c": harnesses.replace(registry["pin_c"], alias_models={"twin": "c-twin"}),
        }
        self.assertTrue(model_compatible_with_harness("pin_a", "twin", custom=shared))

    def test_255_b1_not_reopened_by_multi_provider_acceptance(self) -> None:
        for target in ("aider", "custom_unpinned", "custom_local"):
            self.assertTrue(model_compatible_with_harness(target, "claude-opus-5-5", custom=CUSTOM))
        for target, model in (
            ("codex", "claude-opus-5-5"),
            ("claude", "gpt-6.1-sol"),
            ("claude", "flash"),
            ("custom_pinned", "claude-sonnet-5-5"),
        ):
            with self.subTest(target=target, model=model):
                self.assertFalse(model_compatible_with_harness(target, model, custom=CUSTOM))

    def test_no_hardcoded_vendor_names_in_decision_bodies(self) -> None:
        # Executable code only: string constants (docstring expression statements excluded),
        # identifiers, and attribute names. Docstrings and comments may name vendors.
        for fn in (
            harnesses.model_compatible_with_harness,
            harnesses._pinned_model_provider,
            active_override.resolve_role_override,
        ):
            tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
            docstrings = {
                id(node.body[0].value)
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module))
                and node.body and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant) and isinstance(node.body[0].value.value, str)
            }
            tokens: list[str] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
                    tokens.append(node.value.lower())
                elif isinstance(node, ast.Name):
                    tokens.append(node.id.lower())
                elif isinstance(node, ast.Attribute):
                    tokens.append(node.attr.lower())
                elif isinstance(node, ast.arg):
                    tokens.append(node.arg.lower())
            self.assertTrue(tokens, fn.__name__)
            for vendor in ("anthropic", "openai", "google", "claude", "codex", "gemini"):
                with self.subTest(fn=fn.__name__, vendor=vendor):
                    self.assertFalse([t for t in tokens if vendor in t], tokens)

    def test_vendor_check_ignores_docstrings_but_sees_code(self) -> None:
        def documented() -> str:
            """Mentions claude and codex only in prose."""
            return "neutral"

        def coded() -> str:
            return "claude"

        def tokens_of(fn) -> list[str]:
            tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
            fdef = tree.body[0]
            doc = fdef.body[0].value if isinstance(fdef.body[0], ast.Expr) else None
            return [
                n.value.lower() for n in ast.walk(tree)
                if isinstance(n, ast.Constant) and isinstance(n.value, str) and n is not doc
            ]

        self.assertEqual(tokens_of(documented), ["neutral"])
        self.assertEqual(tokens_of(coded), ["claude"])


# --------------------------------------------------------------------------------------
# Truth table: 2 roles x 8 harness kinds x 6 request shapes x 4 override states
# --------------------------------------------------------------------------------------
# kind: (target, custom, override_model, model_ok, model_foreign, conflict harness,
#        harness inferred from model_ok, harness inferred from model_foreign, accepts_any_model)
KINDS = {
    "claude": ("claude", None, "claude-sonnet-5-5", "claude-opus-5-5", "gpt-6.1-sol", "codex", "claude", "codex", False),
    "codex": ("codex", None, "gpt-6.1-sol", "gpt-6.2-astra", "claude-opus-5-5", "claude", "codex", "claude", False),
    "gemini": ("gemini", None, "gemini-2.5-pro", "gemini-2.5-flash", "claude-opus-5-5", "codex", "agy", "claude", False),
    "agy": ("agy", None, "gemini-4-hydrogen-high", "gemini-4-flash", "gpt-6.1-sol", "claude", "agy", "codex", False),
    "aider": ("aider", CUSTOM, "gpt-5", "gpt-5-mini", "claude-opus-5-5", "claude", "codex", "claude", True),
    "custom_pinned": ("custom_pinned", CUSTOM, "gpt-5", "gpt-5-mini", "claude-sonnet-5-5", "claude", "codex", "claude", False),
    "custom_unpinned": ("custom_unpinned", CUSTOM, "mystery-model", "mystery-model-2", "claude-opus-5-5", "claude", None, "claude", True),
    "custom_local": ("custom_local", CUSTOM, "mystery-model", "mystery-model-2", "claude-opus-5-5", "claude", None, "claude", True),
}
SHAPES = ("unspecified", "match+ok", "match+foreign", "conflict", "model-ok", "model-foreign")
STATES = ("none", "set", "other-role-only", "ignored")


def _cell_inputs(shape: str, model_ok: str, model_foreign: str, target: str, conflict: str) -> dict:
    return {
        "unspecified": {},
        "match+ok": {"requested_harness": target, "requested_model": model_ok},
        "match+foreign": {"requested_harness": target, "requested_model": model_foreign},
        "conflict": {"requested_harness": conflict},
        "model-ok": {"requested_model": model_ok},
        "model-foreign": {"requested_model": model_foreign},
    }[shape]


class TruthTableTests(HermeticCase):
    def setUp(self) -> None:
        super().setUp()
        # One registry snapshot per kind family, built here, outside resolve_role_override.
        self.snapshots = {
            id(None): harnesses.build_registry({}),
            id(CUSTOM): harnesses.build_registry(CUSTOM),
        }

    def _override(self, role: str, state: str, target: str, override_model: str) -> ActiveOverride | None:
        if state == "none":
            return None
        mine = state in ("set", "ignored")
        field = role if mine else ("reviewer" if role == "executor" else "executor")
        return ActiveOverride(**{field: target, f"{field}_model": override_model}, updated_at=NOW.isoformat())

    def _expected(self, kind: str, shape: str, state: str) -> tuple:
        target, _c, ovm, ok, bad, conflict, inf_ok, inf_bad, accepts_any = KINDS[kind]
        if state != "set":
            label = "none" if state == "none" else "valid"
            rows = {
                "unspecified": (None, None),
                "match+ok": (target, ok),
                "match+foreign": (target, bad),
                "conflict": (conflict, None),
                "model-ok": (inf_ok, ok),
                "model-foreign": (inf_bad, bad),
            }
            harness, model = rows[shape]
            return (harness, model, False, False, False, label, None)
        governed = {
            "unspecified": (ovm, True, False),
            "match+ok": (ok, True, False),
            "match+foreign": (bad, True, False) if accepts_any else (ovm, True, True),
            "conflict": (ovm, True, True),
            "model-ok": (ok, True, False),
            "model-foreign": (bad, True, False) if accepts_any else (ovm, True, True),
        }[shape]
        model, applied, enforced = governed
        return (target, model, applied, enforced, False, "valid", None)

    def test_every_cell(self) -> None:
        cells = 0
        for kind, (target, custom, ovm, ok, bad, conflict, *_rest) in KINDS.items():
            for role in ("executor", "reviewer"):
                for shape in SHAPES:
                    for state in STATES:
                        with self.subTest(kind=kind, role=role, shape=shape, state=state):
                            decision = resolve_role_override(
                                role,
                                override=self._override(role, state, target, ovm),
                                ignore_override=(state == "ignored"),
                                registry=self.snapshots[id(custom)],
                                **_cell_inputs(shape, ok, bad, target, conflict),
                            )
                            got = (
                                decision.harness, decision.model, decision.override_applied, decision.enforced,
                                decision.quota_failover_allowed, decision.override_state, decision.override_problem,
                            )
                            self.assertEqual(got, self._expected(kind, shape, state))
                            self.assertIsNone(decision.failover_reason)
                            self.assertFalse(decision.clear_stored_model)
                            if decision.enforced:
                                self.assertIn("active override forces", decision.notice or "")
                            else:
                                self.assertIsNone(decision.notice)
                        cells += 1
        self.assertEqual(cells, 8 * 2 * 6 * 4)

    def test_other_role_only_override_never_governs_this_role(self) -> None:
        override = ActiveOverride(reviewer="codex", reviewer_model="gpt-6.1-sol")
        decision = resolve_role_override("executor", requested_harness="claude", override=override)
        self.assertEqual((decision.harness, decision.override_applied, decision.enforced), ("claude", False, False))

    def test_model_carrying_alias_matches_override_harness(self) -> None:
        override = ActiveOverride(executor="claude", executor_model="claude-opus-5-5")
        decision = resolve_role_override("executor", requested_harness="sonnet", override=override)
        self.assertEqual(
            (decision.harness, decision.model, decision.override_applied, decision.enforced),
            ("claude", "claude-sonnet-5-5", True, False),
        )

    def test_auto_model_is_never_foreign(self) -> None:
        override = ActiveOverride(executor="claude", executor_model="claude-opus-5-5")
        decision = resolve_role_override("executor", requested_model="auto", override=override)
        self.assertEqual((decision.harness, decision.model, decision.enforced), ("claude", "auto", False))

    def test_blank_and_auto_normalization(self) -> None:
        for harness in ("", "  ", "auto", " AUTO "):
            decision = resolve_role_override("executor", requested_harness=harness, requested_model="  ")
            self.assertEqual((decision.harness, decision.model), (None, None), harness)
        decision = resolve_role_override("executor", requested_model="auto", stored_executor="codex")
        self.assertEqual((decision.harness, decision.model), ("codex", "auto"))
        decision = resolve_role_override("executor", stored_executor="auto", stored_model="x-1")
        self.assertEqual((decision.harness, decision.model), (None, None))
        decision = resolve_role_override("executor", stored_executor="codex", stored_model="  ")
        self.assertEqual((decision.harness, decision.model), ("codex", None))

    def test_unknown_harness_token_is_preserved_without_override(self) -> None:
        decision = resolve_role_override("executor", requested_harness="Zzz-Unknown")
        self.assertEqual((decision.harness, decision.model), ("Zzz-Unknown", None))

    def test_alias_resolves_without_override(self) -> None:
        decision = resolve_role_override("reviewer", requested_harness="sonnet")
        self.assertEqual((decision.harness, decision.model), ("claude", "claude-sonnet-5-5"))
        decision = resolve_role_override("reviewer", requested_harness="sonnet", requested_model="claude-opus-5-5")
        self.assertEqual(decision.model, "claude-opus-5-5")

    def test_rejects_bad_inputs(self) -> None:
        with self.assertRaises(ValueError):
            resolve_role_override("planner")
        with self.assertRaises(ValueError):
            resolve_role_override("executor", override_state="bogus")

    def test_resolver_does_no_override_file_io(self) -> None:
        boom = mock.Mock(side_effect=AssertionError("resolver touched the override file"))
        override_file = Path(os.environ["OCX_ACTIVE_OVERRIDE_PATH"])
        real_read_text = Path.read_text

        def read_text(path_self, *args, **kwargs):
            if path_self == override_file:
                raise AssertionError("resolver read the override file")
            return real_read_text(path_self, *args, **kwargs)

        with mock.patch.object(active_override, "inspect_active_override", boom), \
                mock.patch.object(active_override, "load_active_override", boom), \
                mock.patch.object(active_override, "default_override_path", boom), \
                mock.patch.object(Path, "read_text", read_text):
            override = ActiveOverride(executor="codex")
            resolve_role_override("executor", requested_harness="claude", override=override)
            resolve_role_override("reviewer", override=override, override_state="expired")
        boom.assert_not_called()

    @staticmethod
    @contextlib.contextmanager
    def no_filesystem():
        def blocked(name):
            def raiser(*args, **kwargs):
                raise AssertionError(f"filesystem access: {name}{args!r}")
            return raiser

        patches = [
            mock.patch.object(builtins, "open", blocked("builtins.open")),
            mock.patch.object(io, "open", blocked("io.open")),
            mock.patch.object(os, "stat", blocked("os.stat")),
            mock.patch.object(os, "lstat", blocked("os.lstat")),
            mock.patch.object(os, "scandir", blocked("os.scandir")),
            mock.patch.object(os, "listdir", blocked("os.listdir")),
        ]
        for name in ("open", "read_text", "read_bytes", "exists", "is_file", "stat"):
            patches.append(mock.patch.object(Path, name, blocked(f"Path.{name}")))
        patches += [
            mock.patch.object(harnesses, "build_registry", blocked("build_registry")),
            mock.patch.object(harnesses, "_ambient_custom_harnesses", blocked("_ambient_custom_harnesses")),
        ]
        with contextlib.ExitStack() as stack:
            for patch in patches:
                stack.enter_context(patch)
            yield

    def test_guard_really_blocks_filesystem_access(self) -> None:
        with self.no_filesystem():
            for probe in (
                lambda: open(__file__),
                lambda: Path(__file__).exists(),
                lambda: Path(__file__).read_text(),
                lambda: os.stat(__file__),
                lambda: os.listdir("."),
                lambda: harnesses.build_registry({}),
            ):
                with self.assertRaises(AssertionError):
                    probe()

    def _scenarios(self, a: str, b: str, model_a: str, model_b: str) -> list[tuple[str, dict]]:
        """Every decision path, for override harness `a` and a conflicting harness `b`."""
        ov = ActiveOverride(executor=a, executor_model=model_a, reviewer=a, reviewer_model=model_a)
        return [
            ("active", {"override": ov}),
            ("explicit-conflict", {"override": ov, "requested_harness": b}),
            ("compatible-model-only", {"override": ov, "requested_model": model_a}),
            ("foreign-model-only", {"override": ov, "requested_model": model_b}),
            ("stored-executor", {"override": ov, "stored_executor": b, "stored_model": model_b}),
            ("stored-same", {"override": ov, "stored_executor": a, "stored_model": model_a}),
            ("quota-failover", {"override": ov, "requested_harness": b, "failover_reason": "quota_exceeded"}),
            ("no-override", {"requested_harness": b, "requested_model": model_b, "stored_executor": a}),
            ("ignored", {"override": ov, "requested_harness": b, "ignore_override": True}),
            ("corrupt", {"override": None, "override_state": "corrupt", "override_detail": "bad"}),
            ("unreadable", {"override": None, "override_state": "unreadable", "override_detail": "denied"}),
            ("expired", {"override": ov, "override_state": "expired"}),
        ]

    def test_resolver_touches_no_filesystem_at_all(self) -> None:
        snapshot = harnesses.build_registry(CUSTOM)
        pairs = [
            (None, "claude", "codex", "claude-opus-5-5", "gpt-6.1-sol"),
            (None, "codex", "claude", "gpt-6.1-sol", "claude-opus-5-5"),
            (snapshot, "claude", "codex", "claude-opus-5-5", "gpt-6.1-sol"),
            (snapshot, "aider", "claude", "gpt-5", "claude-opus-5-5"),
            (snapshot, "custom_pinned", "claude", "gpt-5", "claude-sonnet-5-5"),
            (snapshot, "custom_unpinned", "codex", "mystery-model", "gpt-6.1-sol"),
            (snapshot, "custom_local", "claude", "mystery-model", "claude-opus-5-5"),
        ]
        ran = 0
        for registry, a, b, model_a, model_b in pairs:
            for name, kwargs in self._scenarios(a, b, model_a, model_b):
                for role in ("executor", "reviewer"):
                    with self.subTest(registry=registry is not None, a=a, scenario=name, role=role):
                        with self.no_filesystem():
                            decision = resolve_role_override(role, registry=registry, **kwargs)
                        self.assertIsInstance(decision, RoleOverrideDecision)
                        ran += 1
        self.assertEqual(ran, len(pairs) * 12 * 2)

    def test_resolver_decisions_under_the_guard(self) -> None:
        snapshot = harnesses.build_registry(CUSTOM)
        with self.no_filesystem():
            conflict = resolve_role_override(
                "executor", registry=snapshot,
                override=ActiveOverride(executor="custom_pinned", executor_model="gpt-5"),
                requested_harness="claude",
            )
            failover = resolve_role_override(
                "executor", registry=snapshot,
                override=ActiveOverride(executor="aider", executor_model="gpt-5"),
                requested_harness="claude", failover_reason="quota_exceeded",
            )
            bad = resolve_role_override("reviewer", override_state="corrupt", override_detail="x")
        self.assertEqual((conflict.harness, conflict.model, conflict.enforced), ("custom_pinned", "gpt-5", True))
        self.assertEqual((failover.harness, failover.quota_failover_allowed, failover.override_applied), ("claude", True, False))
        self.assertIn("pitloop use --reset", bad.override_problem or "")

    def test_registry_snapshot_is_the_only_source_of_harness_names(self) -> None:
        override = ActiveOverride(executor="aider", executor_model="gpt-5")
        builtin_only = harnesses.build_registry({})
        # Built-ins only: "aider" is unknown, so the token is kept as given and nothing is looked up on disk.
        with self.no_filesystem():
            decision = resolve_role_override("executor", override=override, registry=builtin_only)
            default = resolve_role_override("executor", override=override)
        self.assertEqual(decision.harness, "aider")
        self.assertEqual(default.harness, "aider")
        with self.assertRaises(ValueError):
            harnesses.resolve_harness_spec("aider", registry=builtin_only)
        snapshot = harnesses.build_registry(CUSTOM)
        self.assertEqual(harnesses.resolve_harness_spec("aider", registry=snapshot)[0].name, "aider")

    def test_resolve_harness_spec_with_registry_does_no_discovery(self) -> None:
        snapshot = harnesses.build_registry(CUSTOM)
        with self.no_filesystem():
            spec, alias_model = harnesses.resolve_harness_spec("custom_pinned", registry=snapshot)
            self.assertEqual((spec.name, alias_model), ("custom_pinned", None))
            spec, alias_model = harnesses.resolve_harness_spec("sonnet", registry=snapshot)
            self.assertEqual((spec.name, alias_model), ("claude", "claude-sonnet-5-5"))
            with self.assertRaises(ValueError):
                harnesses.resolve_harness_spec("nope", registry=snapshot)
            with self.assertRaises(ValueError):
                harnesses.resolve_harness_spec("  ", registry=snapshot)

    def test_model_compatibility_with_registry_does_no_discovery(self) -> None:
        custom = {
            "pin_a": {"family": "a", "executable": "a", "default_model": "a-1", "model_provider": "openai"},
            "pin_b": {"family": "b", "executable": "b", "default_model": "b-1", "model_provider": "anthropic"},
        }
        built = harnesses.build_registry(custom)
        owned = {**built, "pin_b": harnesses.replace(built["pin_b"], alias_models={"zeta": "b-zeta"})}
        snapshot = harnesses.build_registry(CUSTOM)
        with self.no_filesystem():
            self.assertFalse(model_compatible_with_harness("pin_a", "zeta", registry=owned))
            self.assertTrue(model_compatible_with_harness("pin_b", "zeta", registry=owned))
            self.assertTrue(model_compatible_with_harness("pin_a", "unmapped-thing", registry=owned))
            self.assertTrue(model_compatible_with_harness("claude", "claude-opus-5-5", registry=snapshot))
            self.assertFalse(model_compatible_with_harness("claude", "gpt-6.1-sol", registry=snapshot))
            self.assertTrue(model_compatible_with_harness("aider", "claude-opus-5-5", registry=snapshot))
            self.assertFalse(model_compatible_with_harness("custom_pinned", "claude-sonnet-5-5", registry=snapshot))
            self.assertTrue(model_compatible_with_harness("custom_unpinned", "claude-opus-5-5", registry=snapshot))
            self.assertTrue(model_compatible_with_harness("custom_local", "claude-opus-5-5", registry=snapshot))
            self.assertTrue(model_compatible_with_harness("not-registered", "claude-opus-5-5", registry=snapshot))
            self.assertTrue(model_compatible_with_harness("claude", "auto", registry=snapshot))

    def test_model_compatibility_without_registry_builds_it_at_most_once(self) -> None:
        custom = {
            "pin_a": {"family": "a", "executable": "a", "default_model": "a-1", "model_provider": "openai"},
            "pin_b": {"family": "b", "executable": "b", "default_model": "b-1", "model_provider": "anthropic"},
        }
        built = harnesses.build_registry(custom)
        owned = {**built, "pin_b": harnesses.replace(built["pin_b"], alias_models={"zeta": "b-zeta"})}
        real = harnesses.build_registry
        for model in ("zeta", "gpt-5", "claude-opus-5-5", "unmapped-thing", "auto"):
            with self.subTest(model=model):
                with mock.patch.object(harnesses, "build_registry", wraps=real) as spy:
                    harnesses.model_compatible_with_harness("pin_a", model, custom=owned)
                self.assertLessEqual(spy.call_count, 1)
        with mock.patch.object(harnesses, "build_registry", wraps=real) as spy:
            self.assertFalse(harnesses.model_compatible_with_harness("pin_a", "zeta", custom=owned))
        self.assertEqual(spy.call_count, 1)


# --------------------------------------------------------------------------------------
# Stored executor / stored model (executor role)
# --------------------------------------------------------------------------------------
class StoredContractTests(HermeticCase):
    CODEX = ActiveOverride(executor="codex", executor_model="gpt-6.1-sol")
    CODEX_NO_MODEL = ActiveOverride(executor="codex")

    def run_executor(self, **kwargs) -> RoleOverrideDecision:
        return resolve_role_override("executor", **kwargs)

    def test_override_matching_stored_harness_and_model(self) -> None:
        d = self.run_executor(override=self.CODEX, stored_executor="codex", stored_model="gpt-6.2-astra")
        self.assertEqual((d.harness, d.model, d.override_applied, d.enforced, d.clear_stored_model, d.notice),
                         ("codex", "gpt-6.1-sol", True, False, False, None))
        d = self.run_executor(override=self.CODEX_NO_MODEL, stored_executor="codex", stored_model="gpt-6.2-astra")
        self.assertEqual((d.harness, d.model, d.enforced, d.clear_stored_model), ("codex", "gpt-6.2-astra", False, False))

    def test_override_with_conflicting_stored_harness(self) -> None:
        d = self.run_executor(override=self.CODEX, stored_executor="claude", stored_model="claude-sonnet-5-5")
        self.assertEqual((d.harness, d.model, d.override_applied, d.enforced, d.clear_stored_model),
                         ("codex", "gpt-6.1-sol", True, True, True))
        self.assertIn("overriding stored executor claude", d.notice or "")
        self.assertIn("--ignore-override", d.notice or "")

    def test_override_with_conflicting_stored_harness_and_no_stored_model(self) -> None:
        d = self.run_executor(override=self.CODEX, stored_executor="claude")
        self.assertEqual((d.harness, d.model, d.enforced, d.clear_stored_model), ("codex", "gpt-6.1-sol", True, False))

    def test_incompatible_stored_model_on_same_harness_is_dropped(self) -> None:
        d = self.run_executor(override=self.CODEX, stored_executor="codex", stored_model="claude-opus-5-5")
        self.assertEqual((d.harness, d.model, d.enforced, d.clear_stored_model), ("codex", "gpt-6.1-sol", True, True))
        self.assertIn("overriding stored model claude-opus-5-5", d.notice or "")

    def test_stored_model_without_stored_executor(self) -> None:
        d = self.run_executor(override=self.CODEX_NO_MODEL, stored_model="claude-opus-5-5")
        self.assertEqual((d.harness, d.model, d.enforced, d.clear_stored_model), ("codex", None, True, True))
        d = self.run_executor(override=self.CODEX_NO_MODEL, stored_model="gpt-6.2-astra")
        self.assertEqual((d.harness, d.model, d.enforced, d.clear_stored_model), ("codex", "gpt-6.2-astra", False, False))

    def test_explicit_compatible_request_with_stale_stored_contract(self) -> None:
        d = self.run_executor(
            override=self.CODEX, requested_model="gpt-6.2-astra",
            stored_executor="claude", stored_model="claude-sonnet-5-5",
        )
        self.assertEqual((d.harness, d.model, d.enforced, d.clear_stored_model, d.notice),
                         ("codex", "gpt-6.2-astra", False, True, None))

    def test_explicit_harness_uses_compatible_stored_model_when_override_has_none(self) -> None:
        d = self.run_executor(
            override=self.CODEX_NO_MODEL, requested_harness="codex",
            stored_executor="codex", stored_model="gpt-6.2-astra",
        )
        self.assertEqual((d.harness, d.model, d.clear_stored_model), ("codex", "gpt-6.2-astra", False))
        d = self.run_executor(
            override=self.CODEX_NO_MODEL, requested_harness="codex",
            stored_executor="claude", stored_model="claude-sonnet-5-5",
        )
        self.assertEqual((d.harness, d.model, d.clear_stored_model), ("codex", None, True))

    def test_explicit_conflict_clears_stale_stored_model(self) -> None:
        d = self.run_executor(
            override=self.CODEX, requested_harness="claude",
            stored_executor="claude", stored_model="claude-sonnet-5-5",
        )
        self.assertEqual((d.harness, d.model, d.enforced, d.clear_stored_model), ("codex", "gpt-6.1-sol", True, True))
        self.assertIn("ignoring explicit --executor claude", d.notice or "")

    def test_explicit_model_conflict_notice(self) -> None:
        d = self.run_executor(override=self.CODEX, requested_model="claude-opus-5-5")
        self.assertIn("ignoring explicit --model claude-opus-5-5", d.notice or "")
        self.assertEqual(d.notice, "pitloop: active override forces executor=codex "
                                   "(ignoring explicit --model claude-opus-5-5; pass --ignore-override to bypass)")

    def test_reviewer_ignores_stored_contract(self) -> None:
        override = ActiveOverride(reviewer="codex")
        d = resolve_role_override("reviewer", override=override, stored_executor="claude", stored_model="claude-opus-5-5")
        self.assertEqual((d.harness, d.model, d.enforced, d.clear_stored_model), ("codex", None, False, False))
        d = resolve_role_override("reviewer", stored_executor="claude", stored_model="claude-opus-5-5")
        self.assertEqual((d.harness, d.model, d.clear_stored_model), (None, None, False))

    def test_no_override_preserves_stored_when_unspecified(self) -> None:
        d = self.run_executor(stored_executor="codex", stored_model="gpt-6.2-astra")
        self.assertEqual((d.harness, d.model, d.clear_stored_model, d.override_applied, d.notice),
                         ("codex", "gpt-6.2-astra", False, False, None))

    def test_no_override_explicit_harness_switch_clears_stored_model(self) -> None:
        d = self.run_executor(requested_harness="claude", stored_executor="codex", stored_model="gpt-6.1-sol")
        self.assertEqual((d.harness, d.model, d.clear_stored_model), ("claude", None, True))
        d = self.run_executor(requested_harness="claude", stored_executor="codex")
        self.assertEqual((d.harness, d.model, d.clear_stored_model), ("claude", None, False))

    def test_no_override_same_harness_keeps_stored_model(self) -> None:
        d = self.run_executor(requested_harness="codex", stored_executor="codex", stored_model="gpt-6.2-astra")
        self.assertEqual((d.harness, d.model, d.clear_stored_model), ("codex", "gpt-6.2-astra", False))
        d = self.run_executor(requested_harness="gpt", stored_executor="codex", stored_model="gpt-6.2-astra")
        self.assertEqual((d.harness, d.model, d.clear_stored_model), ("codex", "gpt-6.2-astra", False))
        d = self.run_executor(
            requested_harness="codex", requested_model="gpt-6.1-mini",
            stored_executor="codex", stored_model="gpt-6.2-astra",
        )
        self.assertEqual((d.model, d.clear_stored_model), ("gpt-6.1-mini", False))

    def test_no_override_model_only_inference_clears_when_harness_switches(self) -> None:
        d = self.run_executor(requested_model="claude-opus-5-5", stored_executor="codex", stored_model="gpt-6.1-sol")
        self.assertEqual((d.harness, d.model, d.clear_stored_model), ("claude", "claude-opus-5-5", True))
        d = self.run_executor(requested_model="gpt-6.2-astra", stored_executor="codex", stored_model="gpt-6.1-sol")
        self.assertEqual((d.harness, d.model, d.clear_stored_model), ("codex", "gpt-6.2-astra", False))
        d = self.run_executor(requested_model="claude-opus-5-5", stored_executor="codex")
        self.assertEqual((d.harness, d.clear_stored_model), ("claude", False))

    def test_no_override_unmapped_model_keeps_stored_executor(self) -> None:
        d = self.run_executor(requested_model="mystery-model", stored_executor="codex", stored_model="gpt-6.1-sol")
        self.assertEqual((d.harness, d.model, d.clear_stored_model), ("codex", "mystery-model", False))
        d = self.run_executor(requested_model="mystery-model")
        self.assertEqual((d.harness, d.model, d.clear_stored_model), (None, "mystery-model", False))


# --------------------------------------------------------------------------------------
# Quota failover door
# --------------------------------------------------------------------------------------
class FailoverTests(HermeticCase):
    OVERRIDE = ActiveOverride(executor="codex", executor_model="gpt-6.1-sol", reviewer="codex")

    def test_executor_quota_failover_to_replacement(self) -> None:
        d = resolve_role_override(
            "executor", requested_harness="claude", override=self.OVERRIDE, failover_reason="quota_exceeded",
        )
        self.assertEqual(
            (d.harness, d.model, d.override_applied, d.enforced, d.quota_failover_allowed,
             d.failover_reason, d.override_state, d.override_problem, d.clear_stored_model),
            ("claude", None, False, False, True, "quota_exceeded", "valid", None, False),
        )
        self.assertEqual(
            d.notice,
            "pitloop: quota failover: executor override codex replaced by claude (failover_reason=quota_exceeded)",
        )

    def test_failover_replacement_alias_and_model(self) -> None:
        d = resolve_role_override(
            "executor", requested_harness="sonnet", override=self.OVERRIDE, failover_reason="quota_exceeded",
        )
        self.assertEqual((d.harness, d.model, d.quota_failover_allowed), ("claude", "claude-sonnet-5-5", True))
        d = resolve_role_override(
            "executor", requested_harness="claude", requested_model="claude-opus-5-5",
            override=self.OVERRIDE, failover_reason="quota_exceeded",
        )
        self.assertEqual((d.harness, d.model), ("claude", "claude-opus-5-5"))
        d = resolve_role_override(
            "executor", requested_harness="claude", requested_model="gpt-6.1-sol",
            override=self.OVERRIDE, failover_reason="quota_exceeded",
        )
        self.assertEqual((d.harness, d.model), ("claude", None))  # a foreign model never rides along

    def test_failover_clears_stored_model_of_replaced_executor(self) -> None:
        d = resolve_role_override(
            "executor", requested_harness="claude", override=self.OVERRIDE, failover_reason="quota_exceeded",
            stored_executor="codex", stored_model="gpt-6.2-astra",
        )
        self.assertTrue(d.clear_stored_model)
        d = resolve_role_override(
            "executor", requested_harness="claude", override=self.OVERRIDE, failover_reason="quota_exceeded",
            stored_executor="claude", stored_model="claude-opus-5-5",
        )
        self.assertFalse(d.clear_stored_model)

    def test_failover_with_unknown_replacement_keeps_raw_token(self) -> None:
        d = resolve_role_override(
            "executor", requested_harness="Nope-Harness", override=self.OVERRIDE, failover_reason="quota_exceeded",
        )
        self.assertEqual((d.harness, d.quota_failover_allowed), ("Nope-Harness", True))

    def test_reviewer_quota_failover_is_refused(self) -> None:
        d = resolve_role_override(
            "reviewer", requested_harness="claude", override=self.OVERRIDE, failover_reason="quota_exceeded",
        )
        self.assertEqual(
            (d.harness, d.override_applied, d.enforced, d.quota_failover_allowed, d.failover_reason),
            ("codex", True, True, False, None),
        )
        self.assertIn("active override forces reviewer=codex", d.notice or "")

    def test_other_failover_reasons_are_refused(self) -> None:
        for reason in ("routing", "crash", "timeout", "other"):
            with self.subTest(reason=reason):
                d = resolve_role_override(
                    "executor", requested_harness="claude", override=self.OVERRIDE, failover_reason=reason,
                )
                self.assertEqual(
                    (d.harness, d.model, d.override_applied, d.enforced, d.quota_failover_allowed, d.failover_reason),
                    ("codex", "gpt-6.1-sol", True, True, False, None),
                )
                self.assertIn(f"failover_reason={reason} does not lift the override", d.notice or "")
                self.assertIn("only quota_exceeded does", d.notice or "")

    def test_same_harness_with_quota_reason_is_not_a_failover(self) -> None:
        d = resolve_role_override(
            "executor", requested_harness="codex", override=self.OVERRIDE, failover_reason="quota_exceeded",
        )
        self.assertEqual((d.harness, d.override_applied, d.enforced, d.quota_failover_allowed), ("codex", True, False, False))

    def test_quota_reason_without_explicit_harness_conflict_is_not_a_failover(self) -> None:
        for kwargs in ({}, {"requested_model": "claude-opus-5-5"}):
            d = resolve_role_override(
                "executor", override=self.OVERRIDE, failover_reason="quota_exceeded", **kwargs,
            )
            self.assertFalse(d.quota_failover_allowed, kwargs)
            self.assertEqual(d.harness, "codex")

    def test_failover_reason_without_override_has_no_effect(self) -> None:
        d = resolve_role_override("executor", requested_harness="claude", failover_reason="quota_exceeded")
        self.assertEqual((d.harness, d.quota_failover_allowed, d.failover_reason, d.notice), ("claude", False, None, None))


# --------------------------------------------------------------------------------------
# Finding D: a bad override file is never a silent fallback
# --------------------------------------------------------------------------------------
class BadStateTests(HermeticCase):
    def test_bad_states_always_report_a_problem(self) -> None:
        shapes = {
            "unspecified": {},
            "harness": {"requested_harness": "claude"},
            "model": {"requested_model": "claude-opus-5-5"},
            "stored": {"stored_executor": "codex", "stored_model": "gpt-6.1-sol"},
        }
        for state in sorted(PROBLEM_LOAD_STATES):
            for role in ("executor", "reviewer"):
                for name, kwargs in shapes.items():
                    for override in (None, ActiveOverride(executor="codex", reviewer="codex")):
                        with self.subTest(state=state, role=role, shape=name, override=override is not None):
                            d = resolve_role_override(
                                role, override_state=state, override_detail="boom", override=override, **kwargs,
                            )
                            self.assertTrue(d.override_problem)
                            self.assertIn(state, d.override_problem)
                            self.assertIn("boom", d.override_problem)
                            self.assertIn("pitloop use --reset", d.override_problem)
                            self.assertNotIn("\n", d.override_problem)
                            self.assertEqual(d.notice, d.override_problem)
                            self.assertEqual(d.override_state, state)
                            self.assertFalse(d.override_applied)
                            self.assertFalse(d.enforced)
                            self.assertFalse(d.quota_failover_allowed)
                            clean = resolve_role_override(role, **kwargs)
                            self.assertEqual((d.harness, d.model, d.clear_stored_model),
                                             (clean.harness, clean.model, clean.clear_stored_model))

    def test_ignore_override_silences_the_problem(self) -> None:
        for state in sorted(PROBLEM_LOAD_STATES):
            d = resolve_role_override(
                "executor", override_state=state, override_detail="boom", ignore_override=True,
                requested_harness="claude",
            )
            self.assertEqual((d.override_problem, d.notice, d.override_state, d.harness), (None, None, state, "claude"))

    def test_clean_states_have_no_problem(self) -> None:
        for state in ("none", "valid"):
            d = resolve_role_override("executor", override_state=state)
            self.assertEqual((d.override_problem, d.notice), (None, None))

    def test_explicit_state_none_wins_over_a_supplied_override(self) -> None:
        d = resolve_role_override("executor", override=ActiveOverride(executor="codex"), override_state="none")
        self.assertEqual((d.harness, d.override_applied, d.override_state), (None, False, "none"))

    def test_state_vocabulary(self) -> None:
        self.assertEqual(OVERRIDE_LOAD_STATES, ("none", "valid", "corrupt", "unreadable", "expired"))
        self.assertEqual(PROBLEM_LOAD_STATES, frozenset({"corrupt", "unreadable", "expired"}))


class InspectOverrideTests(HermeticCase):
    def setUp(self) -> None:
        super().setUp()
        self.path = self.root / "override.json"

    def write(self, payload) -> None:
        text = payload if isinstance(payload, str) else json.dumps(payload)
        self.path.write_text(text, encoding="utf-8")

    def inspect(self, **kwargs) -> OverrideInspection:
        return inspect_active_override(self.path, now=NOW, **kwargs)

    def test_missing_file(self) -> None:
        r = self.inspect()
        self.assertEqual((r.load_state, r.status, r.override, r.path, r.problem_text()), ("none", "none", None, self.path, None))

    def test_valid_file(self) -> None:
        self.write({"executor": "codex", "executor_model": "gpt-6.1-sol", "expires_at": (NOW + timedelta(hours=1)).isoformat()})
        r = self.inspect()
        self.assertEqual((r.load_state, r.status), ("valid", "valid"))
        self.assertEqual((r.override.executor, r.override.executor_model), ("codex", "gpt-6.1-sol"))
        self.assertIsNone(r.problem_text())
        self.assertEqual(r.status_fields(), {"override_status": "valid", "override_load_state": "valid"})

    def test_expired_file(self) -> None:
        self.write({"executor": "codex", "expires_at": (NOW - timedelta(minutes=1)).isoformat()})
        r = self.inspect()
        self.assertEqual((r.load_state, r.status, r.override), ("expired", "expired", None))
        self.assertTrue(r.detail.startswith("expired at "))
        self.assertIsNone(load_active_override(self.path, now=NOW))

    def test_expiry_boundary_is_expired(self) -> None:
        self.write({"executor": "codex", "expires_at": NOW.isoformat()})
        self.assertEqual(self.inspect().load_state, "expired")

    def test_never_expires(self) -> None:
        self.write({"executor": "codex", "expires_at": None})
        self.assertEqual(self.inspect().load_state, "valid")

    def test_corrupt_variants(self) -> None:
        cases = {
            "invalid json": "{not json",
            "empty file": "",
            "non-dict list": "[1, 2]",
            "non-dict string": '"codex"',
            "empty roles": json.dumps({"executor": "  ", "reviewer": None}),
            "no roles": "{}",
            "bad expires_at": json.dumps({"executor": "codex", "expires_at": "tomorrow-ish"}),
        }
        for name, payload in cases.items():
            with self.subTest(case=name):
                self.write(payload)
                r = self.inspect()
                self.assertEqual((r.load_state, r.status, r.override), ("corrupt", "corrupt", None))
                self.assertTrue(r.detail)
                self.assertIsNone(load_active_override(self.path, now=NOW))

    def test_non_string_or_blank_expires_at_is_corrupt(self) -> None:
        for raw in (12345, 0, [], {}, True, False, "", "   "):
            with self.subTest(expires_at=raw):
                self.write({"executor": "codex", "expires_at": raw})
                r = self.inspect()
                self.assertEqual((r.load_state, r.status, r.override), ("corrupt", "corrupt", None))
                self.assertIn("expires_at", r.detail)
                self.assertIsNotNone(r.problem_text())
                self.assertIsNone(load_active_override(self.path, now=NOW))

    def test_absent_or_null_expires_at_means_no_expiry(self) -> None:
        self.write({"executor": "codex"})
        self.assertEqual(self.inspect().load_state, "valid")
        self.write({"executor": "codex", "expires_at": None})
        r = self.inspect()
        self.assertEqual((r.load_state, r.override.expires_at), ("valid", None))

    def test_invalid_utf8_is_corrupt(self) -> None:
        self.path.write_bytes(b'{"executor": "\xff\xfe"}')
        r = self.inspect()
        self.assertEqual((r.load_state, r.status), ("corrupt", "corrupt"))

    def test_unreadable_file_without_skipping_as_root(self) -> None:
        self.write({"executor": "codex"})
        with mock.patch.object(Path, "read_text", side_effect=PermissionError(13, "denied")):
            r = self.inspect()
        self.assertEqual((r.load_state, r.status, r.override), ("unreadable", "unreadable", None))
        self.assertIn("PermissionError", r.detail)
        with mock.patch.object(Path, "read_text", side_effect=PermissionError(13, "denied")):
            self.assertIsNone(load_active_override(self.path, now=NOW))

    def test_other_os_errors_are_unreadable(self) -> None:
        self.path.mkdir()
        r = self.inspect()
        self.assertEqual(r.load_state, "unreadable")
        self.assertEqual((r.status, r.override), ("unreadable", None))
        self.assertTrue(r.detail)

    def test_out_of_scope_and_excluded_are_healthy(self) -> None:
        inside, outside = self.root / "work", self.root / "elsewhere"
        inside.mkdir()
        outside.mkdir()
        self.write({"executor": "codex", "scope": str(inside)})
        r = self.inspect(for_path=outside)
        self.assertEqual((r.load_state, r.status, r.override, r.problem_text()), ("none", "out_of_scope", None, None))
        self.assertEqual(self.inspect(for_path=inside).status, "valid")
        self.write({"executor": "codex"})
        r = self.inspect(for_path=outside, exclude_paths=[str(outside)])
        self.assertEqual((r.load_state, r.status, r.override), ("none", "excluded", None))
        self.write({"executor": "codex", "ignore_excludes": True})
        self.assertEqual(self.inspect(for_path=outside, exclude_paths=[str(outside)]).status, "valid")
        self.assertEqual(r.status_fields(), {"override_status": "excluded", "override_load_state": "none"})

    def test_scope_is_judged_before_expiry(self) -> None:
        inside, outside = self.root / "work", self.root / "elsewhere"
        inside.mkdir()
        outside.mkdir()
        self.write({"executor": "codex", "scope": str(inside), "expires_at": (NOW - timedelta(hours=1)).isoformat()})
        self.assertEqual(self.inspect(for_path=outside).status, "out_of_scope")
        self.assertEqual(self.inspect(for_path=inside).load_state, "expired")
        self.assertEqual(self.inspect().load_state, "expired")  # status view: no for_path

    def test_corrupt_is_reported_even_with_for_path(self) -> None:
        self.write("{nope")
        self.assertEqual(self.inspect(for_path=self.root).load_state, "corrupt")

    def test_default_path_follows_env(self) -> None:
        r = inspect_active_override(now=NOW)
        self.assertEqual((r.load_state, r.path), ("none", self.root / "active-override.json"))

    def test_naive_now_is_treated_as_utc(self) -> None:
        self.write({"executor": "codex", "expires_at": (NOW - timedelta(hours=1)).isoformat()})
        r = inspect_active_override(self.path, now=NOW.replace(tzinfo=None))
        self.assertEqual(r.load_state, "expired")

    def test_problem_text_and_status_fields(self) -> None:
        for state in sorted(PROBLEM_LOAD_STATES):
            r = OverrideInspection(state, state, None, self.path, "why\nmultiline")
            text = r.problem_text()
            self.assertIsNotNone(text)
            self.assertNotIn("\n", text)
            for needle in (state, str(self.path), "why multiline", "pitloop use --reset"):
                self.assertIn(needle, text)
            self.assertEqual(r.status_fields(), {
                "override_status": state, "override_load_state": state, "override_problem": text,
            })
        for state in ("none", "valid"):
            self.assertIsNone(OverrideInspection(state, state).problem_text())

    def test_warn_override_problem(self) -> None:
        stream = io.StringIO()
        r = OverrideInspection("corrupt", "corrupt", None, self.path, "bad")
        text = warn_override_problem(r, stream=stream)
        self.assertEqual(text, r.problem_text())
        self.assertEqual(stream.getvalue(), text + "\n")
        stream = io.StringIO()
        self.assertEqual(warn_override_problem("custom line", stream=stream), "custom line")
        self.assertEqual(stream.getvalue(), "custom line\n")
        for empty in (None, "", "  ", OverrideInspection("valid", "valid")):
            stream = io.StringIO()
            self.assertIsNone(warn_override_problem(empty, stream=stream))
            self.assertEqual(stream.getvalue(), "")

    def test_warn_override_problem_defaults_to_stderr(self) -> None:
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            warn_override_problem("to stderr")
        self.assertEqual(err.getvalue(), "to stderr\n")

    def test_load_active_override_delegates(self) -> None:
        self.write({"executor": "codex"})
        self.assertEqual(load_active_override(self.path, now=NOW), self.inspect().override)
        self.assertEqual(load_active_override(self.path, now=NOW).executor, "codex")


# --------------------------------------------------------------------------------------
# build_override_from_args uses capability compatibility
# --------------------------------------------------------------------------------------
class BuildOverrideTests(HermeticCase):
    def test_sibling_harness_keeps_its_model(self) -> None:
        o = build_override_from_args("gemini-2.5-flash", executor="gemini", now=NOW)
        self.assertEqual((o.executor, o.executor_model), ("gemini", "gemini-2.5-flash"))

    def test_sibling_harness_with_model_flag(self) -> None:
        o = build_override_from_args(model="gemini-2.5-flash", executor="gemini", now=NOW)
        self.assertEqual((o.executor, o.executor_model), ("gemini", "gemini-2.5-flash"))
        o = build_override_from_args(model="gemini-2.5-flash", reviewer="agy", now=NOW)
        self.assertEqual((o.reviewer, o.reviewer_model), ("agy", "gemini-2.5-flash"))

    def test_multi_provider_harness_keeps_its_model(self) -> None:
        o = build_override_from_args(
            executor="aider", model="gpt-5", custom_harnesses={"aider": {"bundled": True}}, now=NOW,
        )
        self.assertEqual((o.executor, o.executor_model), ("aider", "gpt-5"))
        o = build_override_from_args(
            "gpt-5", executor="aider", reviewer="aider", custom_harnesses={"aider": {"bundled": True}}, now=NOW,
        )
        self.assertEqual((o.executor_model, o.reviewer_model), ("gpt-5", "gpt-5"))

    def test_custom_unpinned_keeps_any_model(self) -> None:
        o = build_override_from_args(
            executor="custom_unpinned", model="claude-sonnet-5-5", custom_harnesses=CUSTOM, now=NOW,
        )
        self.assertEqual((o.executor, o.executor_model), ("custom_unpinned", "claude-sonnet-5-5"))

    def test_foreign_model_is_rejected_on_pinned_harness(self) -> None:
        cases = [
            (("gpt-6.1-sol",), {"executor": "claude"}, "executor", "claude"),
            (("claude-opus-5-5",), {"executor": "codex"}, "executor", "codex"),
            (("gpt-6.1-sol",), {"reviewer": "claude"}, "reviewer", "claude"),
            ((), {"executor": "claude", "model": "gpt-6.1-sol"}, "executor", "claude"),
            ((), {"reviewer": "codex", "model": "claude-opus-5-5"}, "reviewer", "codex"),
            ((), {"executor": "claude", "model": "flash"}, "executor", "claude"),
        ]
        for args, kwargs, role, harness in cases:
            with self.subTest(args=args, kwargs=kwargs):
                o = build_override_from_args(*args, now=NOW, **kwargs)
                self.assertEqual(getattr(o, role), harness)
                self.assertIsNone(getattr(o, f"{role}_model"))

    def test_foreign_model_still_lands_on_its_own_inferred_role(self) -> None:
        o = build_override_from_args("gpt-6.1-sol", executor="claude", now=NOW)
        self.assertEqual((o.executor, o.executor_model), ("claude", None))
        self.assertEqual((o.reviewer, o.reviewer_model), ("codex", "gpt-6.1-sol"))

    def test_alias_model_is_kept_when_no_base_model(self) -> None:
        o = build_override_from_args(executor="sonnet", now=NOW)
        self.assertEqual((o.executor, o.executor_model), ("claude", "claude-sonnet-5-5"))
        o = build_override_from_args("codex", executor="sonnet", now=NOW)
        self.assertEqual((o.executor, o.executor_model), ("claude", "claude-sonnet-5-5"))

    def test_foreign_model_falls_back_to_alias_model(self) -> None:
        o = build_override_from_args("gpt-6.1-sol", executor="sonnet", now=NOW)
        self.assertEqual((o.executor, o.executor_model), ("claude", "claude-sonnet-5-5"))

    def test_unmapped_model_still_attaches(self) -> None:
        o = build_override_from_args("mystery-model", reviewer="codex", now=NOW)
        self.assertEqual((o.reviewer, o.reviewer_model), ("codex", "mystery-model"))


if __name__ == "__main__":
    unittest.main()
