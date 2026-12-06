"""DRM-11 edge-case tests: model identity change detection and cache invalidation.

The happy-path test (test_drm_11_model_invalidation_on_identity_change) lives in
tests/test_plugin_specs.py. This file covers edge cases around the same feature:
empty/missing model identity, normalization, non-dict responses, attribute-style
responses, exception swallowing, and audit-log behavior.

Verified against the real implementation in dynamic-request-modifier/__init__.py:
- _TURN_EFFORT_CACHE: OrderedDict[(session, turn), effort]
- _TURN_EFFORT_MODEL: Dict[(session, turn), model]
- _LAST_RESPONSE_MODEL: str
- _invalidate_model_cache(old_model) -> int (purges both maps by normalized model)
- _check_model_identity_change(new_model) (audit event "model_identity_change")
- _on_llm_response(request, next_call, **context) (llm_execution middleware)
"""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from typing import cast


def _load_plugin(home: Path, name: str = "drm_under_test_edge"):
    plugin_dir = Path(__file__).resolve().parents[1] / "dynamic-request-modifier"
    spec = importlib.util.spec_from_file_location(name, plugin_dir / "__init__.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["hermes_constants"] = cast(types.ModuleType, types.SimpleNamespace(get_hermes_home=lambda: str(home)))
    spec.loader.exec_module(module)
    return module


class Drm11ModelInvalidationEdgeCaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.mod = _load_plugin(self.home)
        self.audit_path = self.home / "logs" / "dynamic_request_modifier_audit.jsonl"

    def tearDown(self) -> None:
        sys.modules.pop("hermes_constants", None)
        self._tmp.cleanup()

    def _audit_events(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        return [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()]

    def _seed_turn_cache(self, session: str, turn: str, effort: str, model: str) -> None:
        self.mod._TURN_EFFORT_CACHE[(session, turn)] = effort
        self.mod._TURN_EFFORT_MODEL[(session, turn)] = model

    # --- first observation / empty identity ---------------------------------

    def test_first_response_records_model_without_invalidation(self) -> None:
        """First observation of a model sets _LAST_RESPONSE_MODEL without purging."""
        self.mod._check_model_identity_change("qwen4-35b")
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "qwen4-35b")
        self.assertEqual(self._audit_events(), [])

    def test_empty_model_string_is_ignored(self) -> None:
        """An empty model string must not trigger invalidation or update state."""
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        self.mod._check_model_identity_change("")
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "")
        self.assertIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)
        self.assertEqual(self._audit_events(), [])

    def test_none_like_model_is_ignored(self) -> None:
        self.mod._check_model_identity_change(None)  # type: ignore[arg-type]
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "")
        self.assertEqual(self._audit_events(), [])

    # --- normalization --------------------------------------------------------

    def test_provider_prefix_is_normalized_for_comparison(self) -> None:
        """'qwen4-35b' and 'anthropic/qwen4-35b' compare equal -> no invalidation."""
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        self.mod._check_model_identity_change("qwen4-35b")
        self.mod._check_model_identity_change("anthropic/qwen4-35b")
        self.assertIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)
        self.assertEqual(self._audit_events(), [])

    def test_case_insensitive_comparison(self) -> None:
        self._seed_turn_cache("s1", "t1", "high", "Qwen4-35B")
        self.mod._check_model_identity_change("qwen4-35b")
        self.assertIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)
        self.assertEqual(self._audit_events(), [])

    def test_whitespace_is_stripped_before_comparison(self) -> None:
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        self.mod._check_model_identity_change("  qwen4-35b  ")
        self.assertIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)
        self.assertEqual(self._audit_events(), [])

    # --- invalidation purges only matching entries ----------------------------

    def test_invalidation_purges_only_matching_model_entries(self) -> None:
        """A model change purges only entries belonging to the old model."""
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        self._seed_turn_cache("s1", "t2", "medium", "swift-large")
        self._seed_turn_cache("s2", "t1", "low", "qwen4-35b")

        removed = self.mod._invalidate_model_cache("qwen4-35b")
        self.assertEqual(removed, 2)
        self.assertNotIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)
        self.assertNotIn(("s1", "t1"), self.mod._TURN_EFFORT_MODEL)
        self.assertNotIn(("s2", "t1"), self.mod._TURN_EFFORT_CACHE)
        self.assertIn(("s1", "t2"), self.mod._TURN_EFFORT_CACHE)
        self.assertEqual(self.mod._TURN_EFFORT_MODEL[("s1", "t2")], "swift-large")

    def test_invalidation_matches_across_provider_prefix(self) -> None:
        """Entries recorded as 'anthropic/qwen4-35b' are purged by 'qwen4-35b'."""
        self._seed_turn_cache("s1", "t1", "high", "anthropic/qwen4-35b")
        removed = self.mod._invalidate_model_cache("qwen4-35b")
        self.assertEqual(removed, 1)
        self.assertNotIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)

    def test_invalidate_model_cache_with_empty_model_is_noop(self) -> None:
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        removed = self.mod._invalidate_model_cache("")
        self.assertEqual(removed, 0)
        self.assertIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)

    def test_invalidate_model_cache_on_unknown_model_is_noop(self) -> None:
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        removed = self.mod._invalidate_model_cache("never-seen")
        self.assertEqual(removed, 0)
        self.assertIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)

    def test_invalidate_model_cache_on_empty_maps_is_noop(self) -> None:
        self.mod._TURN_EFFORT_CACHE.clear()
        self.mod._TURN_EFFORT_MODEL.clear()
        self.assertEqual(self.mod._invalidate_model_cache("qwen4-35b"), 0)

    # --- audit logging ---------------------------------------------------------

    def test_invalidation_audit_event_shape(self) -> None:
        # _check_model_identity_change only fires when a prior model was observed.
        self.mod._check_model_identity_change("qwen4-35b")
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        self.mod._check_model_identity_change("swift-large")
        events = self._audit_events()
        invalidation = [e for e in events if e.get("event") == "model_identity_change"]
        self.assertEqual(len(invalidation), 1)
        self.assertEqual(invalidation[0]["old_model"], "qwen4-35b")
        self.assertEqual(invalidation[0]["new_model"], "swift-large")
        self.assertEqual(invalidation[0]["purged"], 1)
        self.assertIn("message", invalidation[0])
        self.assertIn("timestamp", invalidation[0])

    def test_no_audit_event_when_model_unchanged(self) -> None:
        self.mod._check_model_identity_change("qwen4-35b")
        self.mod._check_model_identity_change("qwen4-35b")
        self.assertEqual(self._audit_events(), [])

    # --- _on_llm_response middleware -------------------------------------------

    def test_on_llm_response_dict_response_triggers_invalidation(self) -> None:
        # Establish a prior model so the identity change is detected.
        self.mod._check_model_identity_change("qwen4-35b")
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        resp = self.mod._on_llm_response({}, lambda: {"model": "swift-large", "choices": []})
        self.assertEqual(resp["model"], "swift-large")
        self.assertNotIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "swift-large")

    def test_on_llm_response_object_response_with_model_attribute(self) -> None:
        class Resp:
            model = "swift-large"

        # Establish a prior model so the identity change is detected.
        self.mod._check_model_identity_change("qwen4-35b")
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        resp = self.mod._on_llm_response({}, lambda: Resp())
        self.assertEqual(resp.model, "swift-large")
        self.assertNotIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)

    def test_on_llm_response_none_response_is_safe(self) -> None:
        resp = self.mod._on_llm_response({}, lambda: None)
        self.assertIsNone(resp)
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "")

    def test_on_llm_response_missing_model_key_is_safe(self) -> None:
        resp = self.mod._on_llm_response({}, lambda: {"choices": []})
        self.assertEqual(resp, {"choices": []})
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "")

    def test_on_llm_response_model_none_is_safe(self) -> None:
        resp = self.mod._on_llm_response({}, lambda: {"model": None})
        self.assertEqual(resp, {"model": None})
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "")

    def test_on_llm_response_swallows_identity_check_errors(self) -> None:
        """A response whose .model access raises must not break the hook."""

        class BadResp:
            @property
            def model(self):
                raise RuntimeError("provider exploded")

        resp = self.mod._on_llm_response({}, lambda: BadResp())
        self.assertIsInstance(resp, BadResp)

    def test_on_llm_response_next_call_exception_propagates(self) -> None:
        """next_call() runs outside the identity-check try/except; its errors propagate."""

        def boom():
            raise RuntimeError("provider down")

        with self.assertRaises(RuntimeError):
            self.mod._on_llm_response({}, boom)

    # --- consecutive changes ----------------------------------------------------

    def test_consecutive_model_changes_purge_each_old_model(self) -> None:
        # First observation establishes _LAST_RESPONSE_MODEL without purging.
        self.mod._check_model_identity_change("qwen4-35b")
        self._seed_turn_cache("s1", "t1", "high", "qwen4-35b")
        self.mod._check_model_identity_change("swift-large")
        self._seed_turn_cache("s1", "t2", "medium", "swift-large")
        self.mod._check_model_identity_change("hermes-brain")
        self.assertNotIn(("s1", "t1"), self.mod._TURN_EFFORT_CACHE)
        self.assertNotIn(("s1", "t2"), self.mod._TURN_EFFORT_CACHE)
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "hermes-brain")
        events = [e for e in self._audit_events() if e.get("event") == "model_identity_change"]
        self.assertEqual(len(events), 2)


if __name__ == "__main__":
    unittest.main()