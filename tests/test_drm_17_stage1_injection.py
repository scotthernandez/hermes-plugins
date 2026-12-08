"""DRM-17 + Stage 1 tests: sampling-parameter injection and llama-gate hints.

Verified against the real implementation in dynamic-request-modifier/__init__.py:
- _apply_stage1_params(request, settings, provider, user_prompt) -> None (in-place)
- Top-level params (all providers): temperature, top_p, presence_penalty,
  frequency_penalty, max_tokens — injected only when present in settings.
- extra_body params (all providers): top_k, min_p, repeat_penalty.
- Gate hints (local providers ONLY): x_priority, x_queue_timeout, cache_prompt.
- DRM-17 auto-tag: background-review threads/prompts force
  extra_body["x_priority"] = "background" (local only), applied last so it
  wins over a settings-provided x_priority.
- SKIP_MODELS keeps its env-overridable default (not shrunk by this card).
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import cast

_PLUGIN_INIT = Path(__file__).resolve().parents[1] / "dynamic-request-modifier" / "__init__.py"

FULL_SETTINGS = {
    "temperature": 0.7,
    "top_p": 0.95,
    "presence_penalty": 0.1,
    "frequency_penalty": 0.2,
    "max_tokens": 4096,
    "top_k": 40,
    "min_p": 0.05,
    "repeat_penalty": 1.1,
    "x_priority": "normal",
    "x_queue_timeout": 300,
    "cache_prompt": True,
}


def _load_plugin(home: Path, name: str = "drm_under_test_17"):
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_INIT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["hermes_constants"] = cast(
        types.ModuleType, types.SimpleNamespace(get_hermes_home=lambda: str(home))
    )
    spec.loader.exec_module(module)
    return module


def _request(messages: list | None = None) -> dict:
    return {
        "model": "hermes-brain",
        "messages": messages if messages is not None else [
            {"role": "user", "content": "How do I refactor this module?"},
        ],
    }


class Drm17Stage1InjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "config.yaml").write_text("agent:\n  reasoning_effort: ''\n", encoding="utf-8")
        self.mod = _load_plugin(self.home)

    def tearDown(self) -> None:
        sys.modules.pop("hermes_constants", None)
        self._tmp.cleanup()

    # ------------------------------------------------------------------ #
    # Stage 1: top-level sampling params (all providers)
    # ------------------------------------------------------------------ #

    def test_top_level_params_injected_when_present(self) -> None:
        req = _request()
        self.mod._apply_stage1_params(req, FULL_SETTINGS, "local")
        self.assertEqual(req["temperature"], 0.7)
        self.assertEqual(req["top_p"], 0.95)
        self.assertEqual(req["presence_penalty"], 0.1)
        self.assertEqual(req["frequency_penalty"], 0.2)
        self.assertEqual(req["max_tokens"], 4096)

    def test_top_level_params_injected_for_remote_providers_too(self) -> None:
        req = _request()
        self.mod._apply_stage1_params(req, FULL_SETTINGS, "openai")
        self.assertEqual(req["temperature"], 0.7)
        self.assertEqual(req["max_tokens"], 4096)

    def test_absent_settings_keys_are_not_injected(self) -> None:
        req = _request()
        self.mod._apply_stage1_params(req, {"temperature": 0.3}, "local")
        self.assertEqual(req["temperature"], 0.3)
        for key in ("top_p", "presence_penalty", "frequency_penalty", "max_tokens"):
            self.assertNotIn(key, req)

    def test_empty_settings_is_noop_for_params(self) -> None:
        req = _request()
        before = dict(req)
        self.mod._apply_stage1_params(req, {}, "local")
        self.assertEqual(req, before)

    # ------------------------------------------------------------------ #
    # Stage 1: extra_body sampling params (all providers)
    # ------------------------------------------------------------------ #

    def test_extra_body_params_injected_when_present(self) -> None:
        req = _request()
        self.mod._apply_stage1_params(req, FULL_SETTINGS, "local")
        eb = req["extra_body"]
        self.assertEqual(eb["top_k"], 40)
        self.assertEqual(eb["min_p"], 0.05)
        self.assertEqual(eb["repeat_penalty"], 1.1)

    def test_extra_body_params_injected_for_remote_providers_too(self) -> None:
        req = _request()
        self.mod._apply_stage1_params(req, {"top_k": 64}, "anthropic")
        self.assertEqual(req["extra_body"]["top_k"], 64)

    def test_existing_extra_body_fields_preserved(self) -> None:
        req = _request()
        req["extra_body"] = {"reasoning_effort": "high", "custom": "keep"}
        self.mod._apply_stage1_params(req, {"top_k": 40}, "local")
        self.assertEqual(req["extra_body"]["reasoning_effort"], "high")
        self.assertEqual(req["extra_body"]["custom"], "keep")
        self.assertEqual(req["extra_body"]["top_k"], 40)

    # ------------------------------------------------------------------ #
    # DRM-17: gate hints — local providers only
    # ------------------------------------------------------------------ #

    def test_gate_hints_present_for_local_providers(self) -> None:
        for provider in ("local", "custom", "openai_compat", "llama_cpp", ""):
            with self.subTest(provider=provider):
                req = _request()
                self.mod._apply_stage1_params(req, FULL_SETTINGS, provider)
                eb = req["extra_body"]
                self.assertEqual(eb["x_priority"], "normal")
                self.assertEqual(eb["x_queue_timeout"], 300)
                self.assertTrue(eb["cache_prompt"])

    def test_gate_hints_absent_for_remote_providers(self) -> None:
        for provider in ("openai", "anthropic", "azure", "gemini"):
            with self.subTest(provider=provider):
                req = _request()
                self.mod._apply_stage1_params(req, FULL_SETTINGS, provider)
                eb = req.get("extra_body") or {}
                self.assertNotIn("x_priority", eb)
                self.assertNotIn("x_queue_timeout", eb)
                self.assertNotIn("cache_prompt", eb)

    def test_gate_hints_only_injected_when_in_settings(self) -> None:
        req = _request()
        self.mod._apply_stage1_params(req, {"x_priority": "bulk"}, "local")
        eb = req["extra_body"]
        self.assertEqual(eb["x_priority"], "bulk")
        self.assertNotIn("x_queue_timeout", eb)
        self.assertNotIn("cache_prompt", eb)

    # ------------------------------------------------------------------ #
    # DRM-17: background-review auto-tag
    # ------------------------------------------------------------------ #

    def test_bg_prompt_auto_tag_overrides_settings_priority(self) -> None:
        req = _request([{"role": "user", "content": "Review the conversation above and summarize it"}])
        self.mod._apply_stage1_params(req, FULL_SETTINGS, "local", req["messages"][0]["content"])
        self.assertEqual(req["extra_body"]["x_priority"], "background")
        # Other hints still flow through.
        self.assertEqual(req["extra_body"]["x_queue_timeout"], 300)
        self.assertTrue(req["extra_body"]["cache_prompt"])

    def test_bg_thread_auto_tag_fires(self) -> None:
        req = _request()
        main_name = threading.current_thread().name
        try:
            threading.current_thread().name = "bg-review-1"
            self.mod._apply_stage1_params(req, {"x_priority": "normal"}, "local")
            self.assertEqual(req["extra_body"]["x_priority"], "background")
        finally:
            threading.current_thread().name = main_name

    def test_bg_auto_tag_applies_with_empty_settings(self) -> None:
        req = _request()
        self.mod._apply_stage1_params(req, {}, "local", "Review the conversation above and score it")
        self.assertEqual(req["extra_body"]["x_priority"], "background")

    def test_bg_auto_tag_never_emitted_for_remote_providers(self) -> None:
        req = _request()
        prompt = "Review the conversation above and summarize it"
        self.mod._apply_stage1_params(req, FULL_SETTINGS, "openai", prompt)
        eb = req.get("extra_body") or {}
        self.assertNotIn("x_priority", eb)

    def test_non_bg_prompt_keeps_settings_priority(self) -> None:
        req = _request()
        self.mod._apply_stage1_params(req, FULL_SETTINGS, "local", "How do I refactor this module?")
        self.assertEqual(req["extra_body"]["x_priority"], "normal")

    # ------------------------------------------------------------------ #
    # End-to-end through _on_llm_request
    # ------------------------------------------------------------------ #

    def _write_settings(self, settings: dict, pinned: str = "") -> None:
        lines = [f"agent:\n  reasoning_effort: '{pinned}'\n"]
        lines.append("plugins:\n  entries:\n    dynamic-request-modifier:\n      settings:\n")
        for key, value in settings.items():
            lines.append(f"        {key}: {value}\n")
        (self.home / "config.yaml").write_text("".join(lines), encoding="utf-8")
        self.mod._PROFILE_CONFIG_CACHE.clear()

    def test_on_llm_request_injects_stage1_params_local(self) -> None:
        self._write_settings({"temperature": 0.6, "top_k": 40, "x_priority": "normal"})
        req = _request()
        self.mod._on_llm_request(req, provider="local", model="hermes-brain")
        self.assertEqual(req["temperature"], 0.6)
        self.assertEqual(req["extra_body"]["top_k"], 40)
        self.assertEqual(req["extra_body"]["x_priority"], "normal")

    def test_on_llm_request_gate_hints_absent_remote(self) -> None:
        self._write_settings({"temperature": 0.6, "x_priority": "normal", "cache_prompt": True})
        req = _request()
        self.mod._on_llm_request(req, provider="openai", model="gpt-5")
        self.assertEqual(req["temperature"], 0.6)
        eb = req.get("extra_body") or {}
        self.assertNotIn("x_priority", eb)
        self.assertNotIn("cache_prompt", eb)

    def test_on_llm_request_pinned_path_still_injects_stage1(self) -> None:
        self._write_settings({"temperature": 0.4, "max_tokens": 2048}, pinned="high")
        req = _request()
        self.mod._on_llm_request(req, provider="local", model="hermes-brain")
        self.assertEqual(req["temperature"], 0.4)
        self.assertEqual(req["max_tokens"], 2048)
        # Pinned Stage 2 bypass still applies (budget lives in extra_body).
        self.assertEqual(req["extra_body"].get("thinking_budget_tokens"), 2048)

    def test_on_llm_request_bg_review_local_auto_tag(self) -> None:
        self._write_settings({"x_priority": "normal"})
        req = _request([
            {"role": "user", "content": "Review the conversation above and extract decisions"},
        ])
        self.mod._on_llm_request(req, provider="local", model="hermes-brain")
        self.assertEqual(req["extra_body"]["x_priority"], "background")

    # ------------------------------------------------------------------ #
    # SKIP_MODELS default untouched (out of scope for shrinking)
    # ------------------------------------------------------------------ #

    def test_skip_models_default_unchanged(self) -> None:
        self.assertEqual(
            self.mod.DEFAULT_SKIP_MODELS,
            "hermes-routing,hermes-fast,hermes-ops,hermes-compact,hermes-vision-low",
        )
        self.assertEqual(
            self.mod.SKIP_MODELS,
            {"hermes-routing", "hermes-fast", "hermes-ops", "hermes-compact", "hermes-vision-low"},
        )

    def test_skip_models_env_override_still_works(self) -> None:
        import os

        saved = os.environ.get("DYNAMIC_REQUEST_MODIFIER_SKIP_MODELS")
        os.environ["DYNAMIC_REQUEST_MODIFIER_SKIP_MODELS"] = "model-a,model-b"
        try:
            home2 = Path(self._tmp.name)
            mod2 = _load_plugin(home2, name="drm_under_test_17_env")
            self.assertEqual(mod2.SKIP_MODELS, {"model-a", "model-b"})
        finally:
            if saved is None:
                os.environ.pop("DYNAMIC_REQUEST_MODIFIER_SKIP_MODELS", None)
            else:
                os.environ["DYNAMIC_REQUEST_MODIFIER_SKIP_MODELS"] = saved


if __name__ == "__main__":
    unittest.main()