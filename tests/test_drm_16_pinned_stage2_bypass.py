"""DRM-16 edge-case tests: pinned-effort Stage 2 bypass and Qwen4 thinking-disable.

The happy-path pinned test (test_drm_01_skips_when_profile_pins_effort) lives in
tests/test_plugin_specs.py. This file covers the Stage 2 ordering contract:
explicit wire override precedence, none/off thinking-disable (Qwen4 path), exact
thinking_budget_tokens (384/384/1024/2048), classifier+audit skip, non-local
no-op, skipped-model no-op, and unknown pinned-level degradation.

Verified against the real implementation in dynamic-request-modifier/__init__.py:
- _PINNED_THINKING_BUDGETS: {minimal: 384, low: 384, medium: 1024, high: 2048}
- _apply_pinned_effort(request, pinned, provider, model) -> Optional[{"request": request}]
- _on_llm_request gate order: wire override -> skip models -> pinned bypass -> unpinned flow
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


def _load_plugin(home: Path, name: str = "drm_under_test_16"):
    plugin_dir = Path(__file__).resolve().parents[1] / "dynamic-request-modifier"
    spec = importlib.util.spec_from_file_location(name, plugin_dir / "__init__.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["hermes_constants"] = cast(types.ModuleType, types.SimpleNamespace(get_hermes_home=lambda: str(home)))
    spec.loader.exec_module(module)
    return module


class Drm16PinnedStage2Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.mod = _load_plugin(self.home)
        self.audit_path = self.home / "logs" / "dynamic_request_modifier_audit.jsonl"
        self.classifier_calls: list = []

        def _rec(*args, **kwargs):
            self.classifier_calls.append(args)
            return ("high", 0.0)

        self.mod._classify_effort = _rec

    def tearDown(self) -> None:
        sys.modules.pop("hermes_constants", None)
        self._tmp.cleanup()

    def _pin(self, effort: str) -> None:
        (self.home / "config.yaml").write_text(
            f"agent:\n  reasoning_effort: {effort}\n", encoding="utf-8"
        )
        self.mod._PROFILE_CONFIG_CACHE.clear()

    def _audit_events(self) -> list:
        if not self.audit_path.exists():
            return []
        return [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()]

    def _req(self, **kw):
        base = {"messages": [{"role": "user", "content": "check git status"}]}
        base.update(kw)
        return base

    # --- none/off: Qwen4 thinking-disable path ---

    def test_pinned_none_disables_thinking_and_strips_wire_effort(self) -> None:
        self._pin("none")
        result = self.mod._on_llm_request(
            self._req(reasoning_effort="medium"), provider="custom", model="qwen4-local"
        )
        self.assertIsNotNone(result)
        self.assertNotIn("reasoning_effort", result["request"])
        eb = result["request"]["extra_body"]
        self.assertFalse(eb["chat_template_kwargs"]["enable_thinking"])
        self.assertNotIn("reasoning_effort", eb)
        self.assertEqual(self.classifier_calls, [])
        self.assertEqual(self._audit_events(), [])

    def test_pinned_off_same_as_none(self) -> None:
        self._pin("off")
        result = self.mod._on_llm_request(
            self._req(reasoning_effort="medium"), provider="custom", model="qwen4-local"
        )
        self.assertIsNotNone(result)
        self.assertNotIn("reasoning_effort", result["request"])
        self.assertFalse(result["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(self.classifier_calls, [])
        self.assertEqual(self._audit_events(), [])

    def test_pinned_none_strips_extra_body_effort_and_preserves_other_fields(self) -> None:
        self._pin("none")
        result = self.mod._on_llm_request(
            self._req(extra_body={"reasoning_effort": "medium", "temperature": 0.5}),
            provider="custom",
            model="qwen4-local",
        )
        self.assertIsNotNone(result)
        eb = result["request"]["extra_body"]
        self.assertNotIn("reasoning_effort", eb)
        self.assertEqual(eb["temperature"], 0.5)
        self.assertFalse(eb["chat_template_kwargs"]["enable_thinking"])

    # --- minimal/low/medium/high: exact budgets ---

    def test_pinned_budgets_exact(self) -> None:
        for pinned, budget in (("minimal", 384), ("low", 384), ("medium", 1024), ("high", 2048)):
            with self.subTest(pinned=pinned):
                self._pin(pinned)
                result = self.mod._on_llm_request(
                    self._req(reasoning_effort="medium"), provider="custom", model="qwen4-local"
                )
                self.assertIsNotNone(result)
                eb = result["request"]["extra_body"]
                self.assertEqual(eb["thinking_budget_tokens"], budget)
                self.assertTrue(eb["chat_template_kwargs"]["enable_thinking"])
                # DRM-14 sanitizer normalized the CustomProfile default "medium".
                self.assertEqual(result["request"]["reasoning_effort"], "low")
        self.assertEqual(self.classifier_calls, [])
        self.assertEqual(self._audit_events(), [])

    # --- ordering: explicit wire override wins ---

    def test_wire_override_wins_over_pinned(self) -> None:
        self._pin("high")
        result = self.mod._on_llm_request(
            self._req(reasoning_effort="xhigh"), provider="custom", model="qwen4-local"
        )
        # "xhigh" is an explicit wire level: sanitize-only gate, no budget injection.
        self.assertIsNone(result)
        self.assertEqual(self.classifier_calls, [])

        self._pin("none")
        result = self.mod._on_llm_request(
            self._req(reasoning_effort="low"), provider="custom", model="qwen4-local"
        )
        # Explicit "low" wins over pinned none: thinking is NOT force-disabled.
        self.assertIsNone(result)

    # --- degradation paths ---

    def test_pinned_unknown_level_sanitizes_only(self) -> None:
        self._pin("xhigh")
        result = self.mod._on_llm_request(
            self._req(reasoning_effort="medium"), provider="custom", model="qwen4-local"
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["request"]["reasoning_effort"], "low")
        self.assertNotIn("extra_body", result["request"])
        self.assertEqual(self.classifier_calls, [])

    def test_pinned_non_local_provider_untouched(self) -> None:
        self._pin("high")
        request = self._req()
        self.assertIsNone(
            self.mod._on_llm_request(request, provider="anthropic", model="claude-sonnet-4")
        )
        self.assertNotIn("extra_body", request)
        self._pin("none")
        request = self._req()
        self.assertIsNone(
            self.mod._on_llm_request(request, provider="anthropic", model="claude-sonnet-4")
        )
        self.assertNotIn("extra_body", request)
        self.assertEqual(self.classifier_calls, [])

    def test_pinned_skipped_model_sanitizes_only(self) -> None:
        self._pin("high")
        request = self._req()
        self.assertIsNone(
            self.mod._on_llm_request(request, provider="custom", model="hermes-routing")
        )
        self.assertNotIn("extra_body", request)
        self.assertEqual(self.classifier_calls, [])

    # --- unpinned regression: classifier + audit still run ---

    def test_unpinned_still_classifies_and_audits(self) -> None:
        (self.home / "config.yaml").write_text(
            "agent:\n  reasoning_effort: ''\n", encoding="utf-8"
        )
        self.mod._PROFILE_CONFIG_CACHE.clear()
        result = self.mod._on_llm_request(
            self._req(turn_id="t1"), provider="custom", model="qwen4-local"
        )
        self.assertEqual(len(self.classifier_calls), 1)
        self.assertTrue(self.audit_path.exists())
        self.assertIsNotNone(result)


if __name__ == "__main__":
    unittest.main()