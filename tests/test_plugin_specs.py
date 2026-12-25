"""Contract tests backing every expected_behavior requirement in */SPEC.md."""

from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def _fake_hermes_constants(getter) -> types.ModuleType:
    """Build a stand-in ``hermes_constants`` module for sys.modules injection.

    Uses a real ModuleType (sys.modules values must be ModuleType) with
    setattr so pyright does not flag dynamic attribute assignment.
    """
    mod = types.ModuleType("hermes_constants")
    setattr(mod, "get_hermes_home", getter)
    return mod


def _load_plugin(
    plugin_name: str,
    hermes_home: Path,
    monkey_env: dict[str, str] | None = None,
    home_getter=None,
):
    import os

    saved_env: dict[str, str | None] = {}
    if monkey_env:
        for k, v in monkey_env.items():
            saved_env[k] = os.environ.get(k)
            os.environ[k] = v

    getter = home_getter if home_getter is not None else (lambda: str(hermes_home))
    prev_hc = sys.modules.get("hermes_constants")
    sys.modules["hermes_constants"] = _fake_hermes_constants(getter)
    try:
        mod_name = f"test_mod_{plugin_name.replace('-', '_')}"
        spec = importlib.util.spec_from_file_location(mod_name, ROOT / plugin_name / "__init__.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        if prev_hc is None:
            sys.modules.pop("hermes_constants", None)
        else:
            sys.modules["hermes_constants"] = prev_hc
        for k, prev_v in saved_env.items():
            if prev_v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = prev_v


class DynamicRequestModifierSpecTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.active_home = self.home
        (self.home / "config.yaml").write_text("agent:\n  reasoning_effort: ''\n", encoding="utf-8")
        # Any: dynamically-loaded plugin module; tests monkeypatch its attributes.
        self.mod: Any = _load_plugin(
            "dynamic-request-modifier",
            self.home,
            home_getter=lambda: str(self.active_home),
        )
        sys.modules["hermes_constants"] = _fake_hermes_constants(lambda: str(self.active_home))

    def tearDown(self) -> None:
        sys.modules.pop("hermes_constants", None)
        self._tmp.cleanup()

    def test_drm_01_skips_when_profile_pins_effort(self) -> None:
        (self.home / "config.yaml").write_text("agent:\n  reasoning_effort: low\n", encoding="utf-8")
        self.mod._PROFILE_CONFIG_CACHE.clear()
        self.assertIsNone(
            self.mod._on_llm_request(
                {"reasoning_effort": "low", "messages": [{"role": "user", "content": "check git status"}]},
                provider="custom",
                session_id="s1",
                turn_id="t1",
            )
        )
        # Pinned profile with incoming "medium" skips classification, sanitizes wire
        # effort, and applies the DRM-16 Stage 2 pinned budget (low -> 384).
        sanitized = self.mod._on_llm_request(
            {"reasoning_effort": "medium", "messages": [{"role": "user", "content": "check git status"}]},
            provider="custom",
            session_id="s1",
            turn_id="t2",
        )
        self.assertIsNotNone(sanitized)
        self.assertEqual(sanitized["request"]["reasoning_effort"], "low")
        self.assertEqual(sanitized["request"]["extra_body"]["thinking_budget_tokens"], 384)
        self.assertTrue(sanitized["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"])

    def test_drm_02_honors_explicit_wire_effort_except_local_default_medium(self) -> None:
        self.mod._classify_effort = lambda _p: ("low", 5.0)
        for explicit in ("low", "high", "xhigh", "max"):
            self.assertIsNone(
                self.mod._on_llm_request(
                    {"reasoning_effort": explicit, "messages": [{"role": "user", "content": "check git status"}]},
                    provider="custom",
                    session_id="s1",
                    turn_id=f"t-{explicit}",
                )
            )
        self.assertIsNone(
            self.mod._on_llm_request(
                {"extra_body": {"reasoning_effort": "high"}, "messages": [{"role": "user", "content": "check git status"}]},
                provider="custom",
                session_id="s1",
                turn_id="t-eb",
            )
        )
        self.assertIsNone(
            self.mod._on_llm_request(
                {"reasoning_effort": "medium", "messages": [{"role": "user", "content": "check git status"}]},
                provider="openai",
                session_id="s1",
                turn_id="t-cloud",
            )
        )
        local_res = self.mod._on_llm_request(
            {"reasoning_effort": "medium", "messages": [{"role": "user", "content": "check git status"}]},
            provider="custom",
            session_id="s1",
            turn_id="t-local",
        )
        self.assertIsNotNone(local_res)
        self.assertEqual(local_res["request"]["reasoning_effort"], "low")
        self.assertEqual(local_res["request"]["extra_body"]["thinking_budget_tokens"], 384)
        self.assertTrue(local_res["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"])

        local_hi_model = self.mod._on_llm_request(
            {"model": "hermes-code", "reasoning_effort": "medium", "messages": [{"role": "user", "content": "check git status"}]},
            provider="custom",
            model="hermes-code",
            session_id="s1",
            turn_id="t-local-hi",
        )
        self.assertIsNotNone(local_hi_model)
        self.assertEqual(local_hi_model["request"]["reasoning_effort"], "high")

    def test_drm_03_fast_path_trivial_and_short_prompts(self) -> None:
        called = False

        def fail_if_called(_p: str):
            nonlocal called
            called = True
            return "medium", 1.0

        self.mod._classify_effort = fail_if_called
        for prompt in ("hi", "hi!", "thanks.", "status", "ok", "1234567"):
            res = self.mod._on_llm_request(
                {"messages": [{"role": "user", "content": prompt}]},
                provider="local",
                session_id="s1",
                turn_id=f"fast-{prompt}",
            )
            self.assertIsNotNone(res)
            self.assertNotIn("reasoning_effort", res["request"])
            self.assertEqual(res["request"]["extra_body"]["thinking_budget_tokens"], 0)
            self.assertTrue(res["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"])
        self.assertFalse(called)

    def test_drm_04_classifies_turn1_and_falls_back_to_medium_on_error(self) -> None:
        seen_msgs: list[list[dict[str, Any]]] = []

        class FakeCtx:
            class llm:
                @staticmethod
                def complete(messages, **_kw):
                    seen_msgs.append(messages)
                    return types.SimpleNamespace(text="HIGH")

            def register_auxiliary_task(self, *_a, **_kw): pass
            def register_middleware(self, *_a, **_kw): pass
            def register_command(self, *_a, **_kw): pass

        self.mod.register(FakeCtx())
        res = self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": "design a distributed lock protocol"}]},
            provider="local",
            session_id="s1",
            turn_id="t-ok",
        )
        self.assertEqual(res["request"]["extra_body"]["thinking_budget_tokens"], 2048)
        self.assertEqual(seen_msgs[0][1]["content"].count("Input:"), 13)

        def boom(_prompt: str):
            raise TimeoutError("classifier timeout")

        self.mod._classify_effort = boom
        fallback = self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": "explain how this scheduler works"}]},
            provider="local",
            session_id="s1",
            turn_id="t-fail",
        )
        self.assertEqual(fallback["request"]["extra_body"]["thinking_budget_tokens"], 1024)

    def test_drm_05_mutates_request_and_injects_local_budgets(self) -> None:
        prev_twt = self.mod.THINKING_WITH_TOOLS
        try:
            self.mod.THINKING_WITH_TOOLS = "auto"
            self.mod._classify_effort = lambda p: ("none" if "trivial" in p else "high", 4.0)
            local_hi = self.mod._on_llm_request(
                {"messages": [{"role": "user", "content": "deep architecture plan"}]},
                provider="custom",
                session_id="s1",
                turn_id="t-lhi",
            )
            self.assertNotIn("reasoning_effort", local_hi["request"])
            self.assertEqual(local_hi["request"]["extra_body"]["thinking_budget_tokens"], 2048)
            self.assertTrue(local_hi["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"])
            self.assertNotIn("auto_disable_thinking_with_tools", local_hi["request"]["extra_body"]["chat_template_kwargs"])

            local_auto = self.mod._on_llm_request(
                {"reasoning_effort": "auto", "messages": [{"role": "user", "content": "deep architecture plan"}]},
                provider="custom",
                session_id="s1",
                turn_id="t-lauto",
            )
            self.assertEqual(local_auto["request"]["reasoning_effort"], "low")
            self.assertEqual(local_auto["request"]["extra_body"]["thinking_budget_tokens"], 2048)

            local_auto_brain = self.mod._on_llm_request(
                {"model": "hermes-brain", "reasoning_effort": "auto", "messages": [{"role": "user", "content": "deep architecture plan"}]},
                provider="custom",
                model="hermes-brain",
                session_id="s1",
                turn_id="t-lauto-brain",
            )
            self.assertEqual(local_auto_brain["request"]["reasoning_effort"], "high")

            self.mod.THINKING_WITH_TOOLS = "true"
            local_twt_on = self.mod._on_llm_request(
                {"messages": [{"role": "user", "content": "deep architecture plan"}]},
                provider="custom",
                session_id="s1",
                turn_id="t-ltwt-on",
            )
            self.assertIs(
                local_twt_on["request"]["extra_body"]["chat_template_kwargs"]["auto_disable_thinking_with_tools"],
                False,
            )

            self.mod.THINKING_WITH_TOOLS = "false"
            local_twt_off = self.mod._on_llm_request(
                {"messages": [{"role": "user", "content": "deep architecture plan"}]},
                provider="custom",
                session_id="s1",
                turn_id="t-ltwt-off",
            )
            self.assertIs(
                local_twt_off["request"]["extra_body"]["chat_template_kwargs"]["auto_disable_thinking_with_tools"],
                True,
            )

            self.mod.THINKING_WITH_TOOLS = "auto"
            self.mod._classify_effort = lambda _p: ("low", 4.0)
            local_none = self.mod._on_llm_request(
                {"messages": [{"role": "user", "content": "thanks"}]},
                provider="local",
                session_id="s1",
                turn_id="t-lnone",
            )
            self.assertEqual(local_none["request"]["extra_body"]["thinking_budget_tokens"], 0)
            self.assertTrue(local_none["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"])

            cloud = self.mod._on_llm_request(
                {"messages": [{"role": "user", "content": "check repo history quickly"}]},
                provider="anthropic",
                session_id="s1",
                turn_id="t-cloud",
            )
            self.assertEqual(cloud["request"]["reasoning_effort"], "low")
            self.assertNotIn("extra_body", cloud["request"])
        finally:
            self.mod.THINKING_WITH_TOOLS = prev_twt

    def test_drm_06_caches_turn1_and_applies_clean_followup_modes(self) -> None:
        calls = 0

        def count_classify(prompt: str):
            nonlocal calls
            calls += 1
            return ("high" if "high" in prompt else "low"), 3.0

        self.mod._classify_effort = count_classify
        self.mod.CLEAN_FOLLOWUP_MODE = "step_down"

        # high -> low (budget 2048 -> 384) while keeping reasoning_effort and enable_thinking invariant
        t1_hi = self.mod._on_llm_request(
            {"reasoning_effort": "medium", "messages": [{"role": "user", "content": "plan high change"}]},
            provider="local", session_id="s", turn_id="t1",
        )
        f_hi = self.mod._on_llm_request(
            {"reasoning_effort": "medium", "messages": [{"role": "user", "content": "plan high change"}, {"role": "tool", "content": "ok"}]},
            provider="local", session_id="s", turn_id="t1",
        )
        self.assertEqual(t1_hi["request"]["extra_body"]["thinking_budget_tokens"], 2048)
        self.assertEqual(f_hi["request"]["extra_body"]["thinking_budget_tokens"], 384)
        self.assertEqual(t1_hi["request"]["reasoning_effort"], f_hi["request"]["reasoning_effort"])
        self.assertEqual(
            t1_hi["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"],
            f_hi["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"],
        )

        # low -> none under step_down
        self.mod._on_llm_request({"messages": [{"role": "user", "content": "quick low check"}]}, provider="local", session_id="s", turn_id="t2")
        f_lo = self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": "quick low check"}, {"role": "tool", "content": "ok"}]},
            provider="local", session_id="s", turn_id="t2",
        )
        self.assertEqual(f_lo["request"]["extra_body"]["thinking_budget_tokens"], 0)
        self.assertTrue(f_lo["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"])
        self.assertEqual(calls, 2)

        # CLEAN_FOLLOWUP_MODE="low" keeps low -> low
        self.mod.CLEAN_FOLLOWUP_MODE = "low"
        f_keep = self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": "quick low check"}, {"role": "tool", "content": "ok"}]},
            provider="local", session_id="s", turn_id="t2",
        )
        self.assertEqual(f_keep["request"]["extra_body"]["thinking_budget_tokens"], 384)

        # CLEAN_FOLLOWUP_MODE="none" forces high -> none
        self.mod.CLEAN_FOLLOWUP_MODE = "none"
        f_zero = self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": "plan high change"}, {"role": "tool", "content": "ok"}]},
            provider="local", session_id="s", turn_id="t1",
        )
        self.assertEqual(f_zero["request"]["extra_body"]["thinking_budget_tokens"], 0)

    def test_drm_07_tool_error_preserves_or_escalates_effort_and_ignores_null_false_empty(self) -> None:
        self.mod._TURN_EFFORT_CACHE[("s1", "t-hi")] = "high"
        self.mod._TURN_EFFORT_CACHE[("s1", "t-none")] = "none"

        for clean_payload in (
            '{"output": "ok", "exit_code": 0, "error": null}',
            '{"output": "ok", "exit_code": null}',
            '{"error": false}',
            '{"error": ""}',
            'command exited with code 0',
        ):
            r_clean = self.mod._on_llm_request(
                {"messages": [{"role": "tool", "content": clean_payload}]},
                provider="local", session_id="s1", turn_id="t-hi",
            )
            self.assertEqual(r_clean["request"]["extra_body"]["thinking_budget_tokens"], 384, clean_payload)

        for err_payload in (
            '{"error": "404 Not Found"}',
            '{"output": "boom", "exit_code": 1}',
            '{"output": "not found", "exit_code": 127, "error": null}',
            '{"output": "killed", "exit_code": -9, "error": null}',
            'command exited with code 1',
            'Traceback (most recent call last):\n  File "x.py"',
        ):
            r_err = self.mod._on_llm_request(
                {"messages": [{"role": "tool", "content": err_payload}]},
                provider="local", session_id="s1", turn_id="t-hi",
            )
            self.assertEqual(r_err["request"]["extra_body"]["thinking_budget_tokens"], 2048, err_payload)

        r_esc = self.mod._on_llm_request(
            {"messages": [{"role": "tool", "content": "command exited with code 2"}]},
            provider="local", session_id="s1", turn_id="t-none",
        )
        self.assertEqual(r_esc["request"]["extra_body"]["thinking_budget_tokens"], 384)

    def test_drm_08_dynamic_audit_log_path_and_triage_command(self) -> None:
        self.mod._classify_effort = lambda _p: ("low", 21.5)
        self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": "show git status now"}]},
            provider="local", session_id="s1", turn_id="t1",
        )
        audit1 = self.home / "logs" / "dynamic_request_modifier_audit.jsonl"
        self.assertTrue(audit1.exists())

        with tempfile.TemporaryDirectory() as other_tmp:
            other_home = Path(other_tmp)
            self.active_home = other_home
            try:
                self.mod._log_triage("hello", "none", 0.0, "fast_path", "s2")
                audit2 = other_home / "logs" / "dynamic_request_modifier_audit.jsonl"
                self.assertTrue(audit2.exists())
            finally:
                self.active_home = self.home

        summary = self.mod._handle_triage_command("")
        self.assertIn("Total Classified: 1", summary)
        self.assertIn("LOW", summary)
        test_out = self.mod._handle_triage_command("test check status")
        self.assertIn("Effort: **LOW**", test_out)

    def test_drm_09_skips_non_reasoning_models_explicit_nothink_and_bg_review(self) -> None:
        called = False

        def fail_if_called(_p: str):
            nonlocal called
            called = True
            return "high", 5.0

        self.mod._classify_effort = fail_if_called

        for skipped in ("hermes-routing", "openai/hermes-fast", "hermes-ops", "hermes-compact", "hermes-vision-low"):
            self.assertIsNone(
                self.mod._on_llm_request(
                    {"messages": [{"role": "user", "content": "diagnose cluster failure"}]},
                    provider="custom", model=skipped, session_id="s1", turn_id=f"ctx-{skipped}",
                )
            )
            self.assertIsNone(
                self.mod._on_llm_request(
                    {"model": skipped, "messages": [{"role": "user", "content": "diagnose cluster failure"}]},
                    provider="custom", session_id="s1", turn_id=f"req-{skipped}",
                )
            )

        prev_mod_model = self.mod.MODIFIER_MODEL
        try:
            self.mod.MODIFIER_MODEL = "custom/tiny-triage"
            self.assertIsNone(
                self.mod._on_llm_request(
                    {"messages": [{"role": "user", "content": "diagnose cluster failure"}]},
                    provider="custom", model="tiny-triage", session_id="s1", turn_id="t-modmodel",
                )
            )
        finally:
            self.mod.MODIFIER_MODEL = prev_mod_model

        self.assertIsNone(
            self.mod._on_llm_request(
                {
                    "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
                    "messages": [{"role": "user", "content": "diagnose cluster failure"}],
                },
                provider="custom", model="hermes-brain", session_id="s1", turn_id="t-nothink",
            )
        )

        # Background review via prompt prefix
        bg_local = self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": "Review the conversation above and update skills."}]},
            provider="local", model="hermes-brain", session_id="s1", turn_id="t-bg-prompt",
        )
        self.assertIsNotNone(bg_local)
        self.assertEqual(bg_local["request"]["extra_body"]["thinking_budget_tokens"], 384)
        self.assertTrue(bg_local["request"]["extra_body"]["chat_template_kwargs"]["enable_thinking"])

        self.assertIsNone(
            self.mod._on_llm_request(
                {"messages": [{"role": "user", "content": "Review the conversation above and save memory."}]},
                provider="anthropic", model="claude-sonnet", session_id="s1", turn_id="t-bg-cloud",
            )
        )

        # Background review via bg-review thread name
        thread_res: list[Any] = []

        def _run_bg_thread() -> None:
            thread_res.append(
                self.mod._on_llm_request(
                    {"messages": [{"role": "user", "content": "check if any memory rule should be saved"}]},
                    provider="local", model="hermes-brain", session_id="s1", turn_id="t-bg-thread",
                )
            )

        t = threading.Thread(target=_run_bg_thread, name="bg-review")
        t.start()
        t.join(timeout=5)
        self.assertEqual(len(thread_res), 1)
        self.assertEqual(thread_res[0]["request"]["extra_body"]["thinking_budget_tokens"], 384)

        self.assertFalse(called)
        self.assertFalse((self.home / "logs" / "dynamic_request_modifier_audit.jsonl").exists())

    def test_drm_10_strips_wrappers_truncates_classifier_input_and_word_boundary_parse(self) -> None:
        seen_prompts: list[str] = []

        class FakeCtx:
            class llm:
                @staticmethod
                def complete(messages, **_kw):
                    seen_prompts.append(messages[1]["content"])
                    return types.SimpleNamespace(text="Classification: HIGH")

            def register_auxiliary_task(self, *_a, **_kw): pass
            def register_middleware(self, *_a, **_kw): pass
            def register_command(self, *_a, **_kw): pass

        self.mod.register(FakeCtx())

        wrapped_hi = (
            "[Tue 2026-12-01 11:35:56 PST] hi!\n\n"
            "<memory-context>\n"
            "[System note: The following is recalled memory context, NOT new user input.]\n"
            + ("- Long recalled fact about GPU topology and dual RTX 5060 Ti.\n" * 40)
            + "</memory-context>"
        )
        res_hi = self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": wrapped_hi}]},
            provider="local", model="hermes-brain", session_id="s1", turn_id="t-wrap1",
        )
        self.assertEqual(res_hi["request"]["extra_body"]["thinking_budget_tokens"], 0)

        wrapped_thanks = (
            "[2026-12-01T11:35:56-08:00] thanks.\n\n"
            "<system-reminder>extra instructions</system-reminder>"
        )
        res_thanks = self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": wrapped_thanks}]},
            provider="local", model="hermes-brain", session_id="s1", turn_id="t-wrap2",
        )
        self.assertEqual(res_thanks["request"]["extra_body"]["thinking_budget_tokens"], 0)
        self.assertEqual(len(seen_prompts), 0)

        audit_lines = [
            json.loads(line)
            for line in (self.home / "logs" / "dynamic_request_modifier_audit.jsonl").read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual([entry["prompt"] for entry in audit_lines], ["hi!", "thanks."])

        # Long prompt truncation (3,000 chars -> bounded <= 805 chars with head + ... + tail)
        long_prompt = ("HEAD_START " + ("x" * 1500)) + ("y" * 1470) + " TAIL_END"
        self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": long_prompt}]},
            provider="local", model="hermes-brain", session_id="s1", turn_id="t-long",
        )
        self.assertEqual(len(seen_prompts), 1)
        sent_user_block = seen_prompts[0].rsplit("\n\nInput: ", 1)[1].rsplit("\nClassification:", 1)[0]
        self.assertLessEqual(len(sent_user_block), 805)
        self.assertIn("HEAD_START", sent_user_block)
        self.assertIn("\n...\n", sent_user_block)
        self.assertIn("TAIL_END", sent_user_block)

        # Word-boundary parsing
        self.assertEqual(self.mod._parse_effort("SLOW"), "medium")
        self.assertEqual(self.mod._parse_effort("NONEXISTENT"), "medium")
        self.assertEqual(self.mod._parse_effort("FOLLOW"), "medium")
        self.assertEqual(self.mod._parse_effort("Classification: HIGH"), "high")
        self.assertEqual(self.mod._parse_effort("NONE"), "none")

        # LRU eviction of _TURN_EFFORT_CACHE
        self.mod._TURN_EFFORT_CACHE.clear()
        self.mod._classify_effort = lambda _p: ("low", 1.0)
        limit = self.mod._MAX_TURN_CACHE
        for i in range(limit):
            self.mod._TURN_EFFORT_CACHE[("lru", f"t-{i}")] = "low"
        # Touch t-0 so t-1 becomes the least recently used entry
        self.mod._on_llm_request(
            {"messages": [{"role": "tool", "content": "ok"}]},
            provider="local", model="hermes-brain", session_id="lru", turn_id="t-0",
        )
        self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": "explain how kv cache works"}]},
            provider="local", model="hermes-brain", session_id="lru", turn_id="t-new",
        )
        self.assertEqual(len(self.mod._TURN_EFFORT_CACHE), limit)
        self.assertIn(("lru", "t-0"), self.mod._TURN_EFFORT_CACHE)
        self.assertIn(("lru", "t-new"), self.mod._TURN_EFFORT_CACHE)
        self.assertNotIn(("lru", "t-1"), self.mod._TURN_EFFORT_CACHE)

    def test_effort_remap_model_specific(self) -> None:
        """Model-specific effort remapping (e.g., qwen4:medium=low) for models that reject certain levels."""
        # Test remapping function directly
        self.mod.EFFORT_REMAP = [("qwen4", "medium", "low")]
        self.assertEqual(self.mod._remap_effort_for_model("/models/gguf/Qwen4-35B-A3B/model.gguf", "medium"), "low")
        self.assertEqual(self.mod._remap_effort_for_model("qwen4-35b-a3b", "medium"), "low")
        self.assertEqual(self.mod._remap_effort_for_model("qwen4-35b-a3b", "high"), "high")  # only medium remapped
        self.assertEqual(self.mod._remap_effort_for_model("hermes-brain", "medium"), "medium")  # no match

        # Test with multiple remapping rules
        self.mod.EFFORT_REMAP = [("qwen4", "medium", "low"), ("hermes-vision", "medium", "low")]
        self.assertEqual(self.mod._remap_effort_for_model("qwen4-model", "medium"), "low")
        self.assertEqual(self.mod._remap_effort_for_model("hermes-vision-model", "medium"), "low")
        self.assertEqual(self.mod._remap_effort_for_model("hermes-brain", "medium"), "medium")  # no match

        # Test that empty EFFORT_REMAP is a no-op
        self.mod.EFFORT_REMAP = []
        self.assertEqual(self.mod._remap_effort_for_model("qwen4-model", "medium"), "medium")

        # Test integration with _apply_effort for local provider
        self.mod.EFFORT_REMAP = [("qwen4", "medium", "low")]
        request = {"messages": [{"role": "user", "content": "test"}], "reasoning_effort": "auto"}
        result = self.mod._apply_effort(request, "medium", provider="local", model="qwen4-35b")
        # For local providers, "auto"/"medium" normalize to wire-safe "low" and budget reflects remapped effort
        self.assertEqual(result["request"]["reasoning_effort"], "low")
        self.assertEqual(result["request"]["extra_body"]["thinking_budget_tokens"], 384)  # low budget

        # Test integration with _apply_effort for non-local provider
        request = {"messages": [{"role": "user", "content": "test"}]}
        result = self.mod._apply_effort(request, "medium", provider="openai", model="qwen4-35b")
        self.assertEqual(result["request"]["reasoning_effort"], "low")  # remapped

        # Reset for other tests
        self.mod.EFFORT_REMAP = []

    def test_drm_11_model_invalidation_on_identity_change(self) -> None:
        """DRM-11: model identity change purges old-model cache entries and audits the switch."""
        # Seed the turn cache with entries attributed to the old model via a real request cycle.
        self.mod._classify_effort = lambda _p: ("high", 1.0)
        self.mod._on_llm_request(
            {"messages": [{"role": "user", "content": "plan the migration carefully"}]},
            provider="local",
            model="qwen4-35b",
            session_id="s1",
            turn_id="t-old",
        )
        self.assertIn(("s1", "t-old"), self.mod._TURN_EFFORT_CACHE)
        self.assertEqual(self.mod._TURN_EFFORT_MODEL[("s1", "t-old")], "qwen4-35b")

        # First response establishes the baseline model identity (no invalidation).
        resp = self.mod._on_llm_response({}, lambda: {"model": "qwen4-35b", "choices": []})
        self.assertEqual(resp["model"], "qwen4-35b")
        self.assertIn(("s1", "t-old"), self.mod._TURN_EFFORT_CACHE)
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "qwen4-35b")

        # Provider now serves from a different model: old-model entries must be purged.
        resp = self.mod._on_llm_response({}, lambda: {"model": "swift-large", "choices": []})
        self.assertEqual(resp["model"], "swift-large")  # response is never modified
        self.assertNotIn(("s1", "t-old"), self.mod._TURN_EFFORT_CACHE)
        self.assertNotIn(("s1", "t-old"), self.mod._TURN_EFFORT_MODEL)
        self.assertEqual(self.mod._LAST_RESPONSE_MODEL, "swift-large")

        # New model starts with a clean cache state.
        self.assertFalse(
            [k for k, m in self.mod._TURN_EFFORT_MODEL.items() if self.mod._normalize_model_name(m) == "swift-large"]
        )

        # Invalidation event is recorded in the audit log with the required message.
        audit_file = self.mod._get_audit_log_file()
        self.assertTrue(audit_file.exists())
        events = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        invalidations = [e for e in events if e.get("event") == "model_identity_change"]
        self.assertEqual(len(invalidations), 1)
        self.assertEqual(invalidations[0]["old_model"], "qwen4-35b")
        self.assertEqual(invalidations[0]["new_model"], "swift-large")
        self.assertEqual(invalidations[0]["purged"], 1)
        self.assertEqual(invalidations[0]["message"], "[DRM] Invalidation: qwen4-35b → swift-large")

        # Same-model responses do not trigger further invalidations.
        self.mod._on_llm_response({}, lambda: {"model": "swift-large", "choices": []})
        events = [json.loads(line) for line in audit_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(len([e for e in events if e.get("event") == "model_identity_change"]), 1)

        # Direct purge helper: entries attributed to another model survive.
        self.mod._TURN_EFFORT_CACHE[("s2", "t-x")] = "low"
        self.mod._TURN_EFFORT_MODEL[("s2", "t-x")] = "qwen4-35b"
        self.mod._TURN_EFFORT_CACHE[("s2", "t-y")] = "medium"
        self.mod._TURN_EFFORT_MODEL[("s2", "t-y")] = "hermes-brain"
        self.assertEqual(self.mod._invalidate_model_cache("qwen4-35b"), 1)
        self.assertNotIn(("s2", "t-x"), self.mod._TURN_EFFORT_CACHE)
        self.assertIn(("s2", "t-y"), self.mod._TURN_EFFORT_CACHE)

    def test_drm_14_sanitizes_local_wire_effort_and_nested_reasoning(self) -> None:
        """DRM-14: local wire sanitization remaps medium/minimal, strips nested reasoning, and handles enable_thinking=false."""
        self.mod._classify_effort = lambda _p: ("medium", 2.0)

        # (a) hermes-code + "medium" + nested reasoning dicts -> "high", nested dicts stripped
        res_code = self.mod._on_llm_request(
            {
                "model": "hermes-code",
                "reasoning_effort": "medium",
                "reasoning": {"enabled": True, "effort": "medium"},
                "extra_body": {"reasoning": {"effort": "medium"}},
                "messages": [{"role": "user", "content": "refactor the admission gate carefully"}],
            },
            provider="local",
            model="hermes-code",
            session_id="s14",
            turn_id="t14-a",
        )
        self.assertIsNotNone(res_code)
        self.assertEqual(res_code["request"]["reasoning_effort"], "high")
        self.assertNotIn("reasoning", res_code["request"])
        self.assertNotIn("reasoning", res_code["request"]["extra_body"])

        # (b) skipped model (hermes-ops) + enable_thinking=False + "medium" -> reasoning_effort stripped
        res_ops = self.mod._on_llm_request(
            {
                "model": "hermes-ops",
                "reasoning_effort": "medium",
                "reasoning": {"enabled": False},
                "extra_body": {
                    "reasoning_effort": "medium",
                    "chat_template_kwargs": {"enable_thinking": False},
                },
                "messages": [{"role": "user", "content": "check prometheus targets"}],
            },
            provider="local",
            model="hermes-ops",
            session_id="s14",
            turn_id="t14-b",
        )
        self.assertIsNotNone(res_ops)
        self.assertNotIn("reasoning_effort", res_ops["request"])
        self.assertNotIn("reasoning", res_ops["request"])
        self.assertNotIn("reasoning_effort", res_ops["request"]["extra_body"])

        # (c) "minimal" -> "low" on local provider (early-exit path)
        res_min = self.mod._on_llm_request(
            {"model": "hermes-brain", "reasoning_effort": "minimal", "messages": [{"role": "user", "content": "check status"}]},
            provider="custom",
            model="hermes-brain",
            session_id="s14",
            turn_id="t14-c",
        )
        self.assertIsNotNone(res_min)
        self.assertEqual(res_min["request"]["reasoning_effort"], "low")

        # (d) cache override (_record_remap) respected even over _HIGH_REASONING_LOCAL_MODELS default
        self.mod._record_remap("hermes-code", "medium", "low", manual=True)
        res_cached = self.mod._apply_effort(
            {"model": "hermes-code", "reasoning_effort": "medium", "messages": [{"role": "user", "content": "edit file"}]},
            "medium",
            provider="local",
            model="hermes-code",
        )
        self.assertEqual(res_cached["request"]["reasoning_effort"], "low")

        # (e) "xhigh" accepted in VALID_EFFORT_LEVELS
        self.assertIn("xhigh", self.mod.VALID_EFFORT_LEVELS)

    # --- Spec-hook wrappers: verified_by targets for DRM-12/13/16/17/18 ---
    # The real suites live in dedicated modules (loaded via unittest discovery);
    # these wrappers exist so scripts/validate_plugins.py can resolve every
    # SPEC.md verified_by id against tests/test_plugin_specs.py.

    def _run_dedicated_suite(self, module_name: str, class_name: str | list[str]) -> None:
        import io
        import unittest as _unittest

        spec = importlib.util.spec_from_file_location(module_name, ROOT / "tests" / f"{module_name}.py")
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        names = [class_name] if isinstance(class_name, str) else class_name
        suite = _unittest.TestSuite(
            _unittest.defaultTestLoader.loadTestsFromTestCase(getattr(mod, n)) for n in names
        )
        result = _unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
        self.assertTrue(
            result.wasSuccessful(),
            f"{module_name}.{class_name} failed: {result.failures + result.errors}",
        )

    def test_drm_12_ttl_expiration_with_manual_exempt(self) -> None:
        self._run_dedicated_suite("test_drm_12_ttl_expiration_with_manual_exempt", "Drm12TtlExpirationTests")

    def test_drm_13_cli_inspect_reset_add(self) -> None:
        self._run_dedicated_suite("test_drm_13_cli_inspect_reset_add", "Drm13CliTests")

    def test_drm_15_profile_channel_settings(self) -> None:
        self._run_dedicated_suite("test_load_profile_config", "LoadProfileConfigTests")

    def test_drm_16_pinned_stage2_bypass(self) -> None:
        self._run_dedicated_suite("test_drm_16_pinned_stage2_bypass", "Drm16PinnedStage2Tests")

    def test_drm_17_stage1_injection(self) -> None:
        self._run_dedicated_suite("test_drm_17_stage1_injection", "Drm17Stage1InjectionTests")

    def test_drm_18_classifier_modes(self) -> None:
        self._run_dedicated_suite(
            "test_drm_18_classifier_modes",
            [
                "ClassifierModeSelectionTests",
                "HeuristicRegexTierTests",
                "EmbeddingFallbackTests",
                "AuditSourcesTests",
            ],
        )


class ToolCleanGuardSpecTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.active_home = self.home
        # Any: dynamically-loaded plugin module; tests monkeypatch its attributes.
        self.mod: Any = _load_plugin(
            "tool-clean-guard",
            self.home,
            home_getter=lambda: str(self.active_home),
        )
        sys.modules["hermes_constants"] = _fake_hermes_constants(lambda: str(self.active_home))

    def tearDown(self) -> None:
        sys.modules.pop("hermes_constants", None)
        self._tmp.cleanup()

    def test_tcg_01_blocks_leaked_delimiters_in_path(self) -> None:
        for tool_name in ("write_file", "patch"):
            res = self.mod._on_pre_tool_call(tool_name, {"path": "/tmp/a.py</parameter>", "content": "x = 1"})
            self.assertEqual(res["action"], "block")

    def test_tcg_02_strips_motd_and_delimiters_non_markup_only(self) -> None:
        banner = (
            "\nDebian GNU/Linux 12 (bookworm) Proxmox LXC Container\n"
            "Provided by: community-scripts ORG\n"
            "OS: Debian 12\nHostname: test\nIP Address: 10.0.0.1\n\n"
        )
        res = self.mod._on_pre_tool_call(
            "write_file",
            {"path": "/tmp/app.py", "content": banner + "x = 1\n</content>\n<|im_end|>"},
        )
        self.assertEqual(res["action"], "modify")
        self.assertEqual(res["args"]["content"], "x = 1\n")

        md_res = self.mod._on_pre_tool_call(
            "write_file",
            {"path": "/tmp/notes.md", "content": "# doc\n</content>\n"},
        )
        self.assertIsNone(md_res)

    def test_tcg_03_blocks_invalid_py_json_env_and_systemd_syntax(self) -> None:
        bad_cases = [
            ("/tmp/bad.py", "def broken(:\n    pass\n"),
            ("/tmp/bad.json", '{"a": 1'),
            ("/tmp/.env", "NOT VALID LINE\n"),
            ("/tmp/.env.prod", "KEY=\x1b[31mred\x1b[0m\n"),
            ("/tmp/app.service", "ExecStart=/bin/true\n"),
            ("/tmp/app.container", "[Container]\nNoEqualsHere\n"),
        ]
        for path, content in bad_cases:
            res = self.mod._on_pre_tool_call("write_file", {"path": path, "content": content})
            self.assertIsNotNone(res, f"Expected block for {path}")
            self.assertEqual(res["action"], "block", path)

        good_cases = [
            ("/tmp/ok.py", "x = 1\n"),
            ("/tmp/ok.json", '{"a": 1}'),
            ("/tmp/.env", 'FOO="hello\nworld"\nexport BAR=baz\n'),
            ("/tmp/ok.service", "[Unit]\nDescription=Test\n\n[Service]\nExecStart=/bin/true \\\n  --flag\n"),
        ]
        for path, content in good_cases:
            self.assertIsNone(self.mod._on_pre_tool_call("write_file", {"path": path, "content": content}), path)

    def test_tcg_04_strips_trailing_delimiters_on_execute_code(self) -> None:
        res = self.mod._on_pre_tool_call("execute_code", {"code": "print(1)\n</tool_call>"})
        self.assertEqual(res, {"action": "modify", "args": {"code": "print(1)\n"}})

        res_nl = self.mod._on_pre_tool_call("execute_code", {"code": "print(1)\n</tool_call>\n"})
        self.assertEqual(res_nl, {"action": "modify", "args": {"code": "print(1)\n"}})

        res_inline = self.mod._on_pre_tool_call("execute_code", {"code": "print(1)</tool_call>"})
        self.assertEqual(res_inline, {"action": "modify", "args": {"code": "print(1)"}})

        res_crlf = self.mod._on_pre_tool_call("execute_code", {"code": "print(1)\r\n</tool_call>"})
        self.assertEqual(res_crlf, {"action": "modify", "args": {"code": "print(1)\r\n"}})

    def test_tcg_05_strips_trailing_delimiters_on_patch_fields(self) -> None:
        res = self.mod._on_pre_tool_call(
            "patch",
            {"path": "/tmp/a.py", "new_string": "x = 2\n</parameter>", "patch": "+x = 2\n</content>"},
        )
        self.assertEqual(res, {"action": "modify", "args": {"new_string": "x = 2\n", "patch": "+x = 2\n"}})

        self.assertIsNone(
            self.mod._on_pre_tool_call("patch", {"path": "/tmp/a.md", "new_string": "hi\n</content>"})
        )

    def test_tcg_06_records_execute_code_syntax_error_post_tool_call(self) -> None:
        self.mod._on_post_tool_call("execute_code", result="SyntaxError: invalid syntax", session_id="s1")
        events = (self.home / "logs" / "tool_clean_guard_events.jsonl").read_text(encoding="utf-8")
        self.assertIn("execute_code_syntax_error", events)

    def test_tcg_07_dynamic_events_file_and_command_summary(self) -> None:
        self.mod._on_pre_tool_call("write_file", {"path": "/tmp/bad.py", "content": "def x("}, session_id="s1")
        with tempfile.TemporaryDirectory() as other_tmp:
            other_home = Path(other_tmp)
            self.active_home = other_home
            try:
                self.mod._on_pre_tool_call("execute_code", {"code": "a=1</tool_call>"}, session_id="s2")
                self.assertTrue((other_home / "logs" / "tool_clean_guard_events.jsonl").exists())
            finally:
                self.active_home = self.home

        summary = self.mod._handle_write_guard_command("--ignored")
        self.assertIn("Tool Clean Guard Summary", summary)
        self.assertIn("syntax_blocked", summary)
        entries = [json.loads(line) for line in (self.home / "logs" / "tool_clean_guard_events.jsonl").read_text().splitlines()]
        self.assertEqual(len(entries), 1)

    def test_tcg_08_validates_yaml_with_homelab_safeguards(self) -> None:
        bad_cases = [
            ("/tmp/bad.yaml", "msg: foo: bar\n"),
            ("/tmp/tab.yml", "a:\n\tb: 1\n"),
            ("/tmp/compose.yml", "services:\n  app:\n    image: a\n  app:\n    image: b\n"),
            ("/tmp/ha.yaml", "x: !custom\n  a: 1\n  a: 2\n"),
            ("/tmp/anchor.yaml", "a: &a\n  x: 1\n  x: 2\nc:\n  <<: *a\n"),
            ("/tmp/evil.yaml", "x: !!python/object/apply:os.system ['echo hi']\n"),
            (
                "/config/templates/sensors.yaml",
                "template:\n"
                "  - sensor:\n"
                "      - name: SOC\n"
                "        state: >\n"
                "          {% if true %}{{ states('sensor.soc') }}{% endif %}\n"
                "        attributes:\n"
                "          note: bad: colon\n",
            ),
        ]
        for path, content in bad_cases:
            res = self.mod._on_pre_tool_call("write_file", {"path": path, "content": content})
            self.assertIsNotNone(res, f"Expected block for {path}")
            self.assertEqual(res["action"], "block", path)

        unquoted_jinja = self.mod._on_pre_tool_call(
            "write_file",
            {"path": "/tmp/unquoted.yaml", "content": "value_template: {{ states('sensor.soc') }}\n"},
        )
        self.assertIsNotNone(unquoted_jinja)
        self.assertEqual(unquoted_jinja["action"], "block")
        self.assertIn("wrap the value in quotes", unquoted_jinja["message"])

        good_cases = [
            (
                "/config/configuration.yaml",
                "api_key: !secret my_key\n"
                "automation: !include automations.yaml\n"
                "items: !include_dir_merge_list dir/\n"
                "env: !env_var FOO\n"
                "lambda: !lambda 'return 1;'\n",
            ),
            (
                "/config/automations.yaml",
                "automation:\n"
                "  - alias: Test\n"
                "    value_template: \"{{ states('sensor.soc') | int > 90 }}\"\n"
                "    message: >\n"
                "      {%- if true -%}ok{%- endif -%}\n",
            ),
            (
                "/.github/workflows/ci.yml",
                "on:\n"
                "  push:\n"
                "    branches: [main]\n"
                "jobs:\n"
                "  t:\n"
                "    if: ${{ github.ref == 'refs/heads/main' }}\n"
                "    runs-on: ubuntu-latest\n",
            ),
            ("/tmp/multi.yaml", "---\na: 1\n---\nb: 2\n...\n"),
            ("/tmp/merge.yml", "a: &a\n  x: 1\nb: &b\n  x: 2\n  y: 3\nc:\n  <<: [*a, *b]\n  x: 9\n"),
            ("/tmp/types.yaml", "1: one\ntrue: yes\n0: zero\nfalse: no\n"),
            ("/charts/cm.yaml", "name: {{ .Release.Name }}\n{{- if .Values.enabled }}\nfoo: bar\n{{- end }}\n"),
            ("/ansible/hosts.yml", "{% for h in hosts %}\n- {{ h }}\n{% endfor %}\n"),
            ("/ansible/list.yml", "items:\n  {% for x in xs %}\n  - {{ x }}\n  {% endfor %}\n"),
        ]
        for path, content in good_cases:
            self.assertIsNone(self.mod._on_pre_tool_call("write_file", {"path": path, "content": content}), path)

        repaired = self.mod._on_pre_tool_call("write_file", {"path": "/tmp/repaired.yaml", "content": "a: 1\n</content>"})
        self.assertEqual(repaired, {"action": "modify", "args": {"content": "a: 1\n"}})


class TestLoopGuardSpec(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.mod: Any = _load_plugin("loop-guard", self.home)
        sys.modules["hermes_constants"] = _fake_hermes_constants(lambda: str(self.home))
        self.mod._SESSION_HISTORY.clear()

    def tearDown(self) -> None:
        sys.modules.pop("hermes_constants", None)
        self._tmp.cleanup()

    def test_lg_01_blocks_consecutive_repeats(self) -> None:
        self.assertIsNone(self.mod._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1"))
        self.assertIsNone(self.mod._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1"))
        res = self.mod._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1")
        self.assertIsNotNone(res)
        self.assertEqual(res["action"], "block")

    def test_lg_02_blocks_window_repeats_and_isolates_sessions(self) -> None:
        self.assertIsNone(self.mod._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1"))
        self.assertIsNone(self.mod._on_pre_tool_call("terminal", {"command": "pwd"}, session_id="s1"))
        self.assertIsNone(self.mod._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1"))
        self.assertIsNone(self.mod._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1"))
        blocked = self.mod._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1")
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["action"], "block")
        self.assertIsNone(self.mod._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s2"))

    def test_lg_03_logs_events_and_summarizes_command(self) -> None:
        for _ in range(3):
            self.mod._on_pre_tool_call("terminal", {"command": "id"}, session_id="s1")
        events_path = self.home / "logs" / "loop_guard_events.jsonl"
        self.assertTrue(events_path.is_file())
        out = self.mod._handle_loop_guard_command()
        self.assertIn("total blocked: 1", out)
        self.assertIn("terminal", out)


class TestMemoryGuardSpec(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        (self.home / "memories").mkdir(parents=True, exist_ok=True)
        (self.home / "hindsight").mkdir(parents=True, exist_ok=True)
        (self.home / "hindsight" / "config.json").write_text(
            json.dumps({"api_url": "http://127.0.0.1:8888", "bank_id": "test-bank"}),
            encoding="utf-8",
        )
        (self.home / "config.yaml").write_text("memory:\n  memory_char_limit: 300\n", encoding="utf-8")
        self.mod: Any = _load_plugin("memory-guard", self.home)
        sys.modules["hermes_constants"] = _fake_hermes_constants(lambda: str(self.home))
        self.mod._IN_FLIGHT.clear()
        self.mod._LAST_RUN.clear()

    def tearDown(self) -> None:
        sys.modules.pop("hermes_constants", None)
        self._tmp.cleanup()

    def test_mg_01_sanitizes_memory_writes_preserving_anchors(self) -> None:
        res = self.mod._on_pre_tool_call(
            "memory",
            {
                "action": "patch",
                "old_text": "keep</content>anchor",
                "new_text": "fixed</atem:END_OF_TURN>?§next",
            },
        )
        self.assertEqual(res, {"action": "modify", "args": {"new_text": "fixed\n§\nnext"}})
        self.assertIsNone(self.mod._on_pre_tool_call("memory", {"action": "add", "content": "clean"}))

    def test_mg_02_compacts_with_cas_and_preserves_pinned(self) -> None:
        import stat

        pinned = "Strict rule: never modify live config without explicit approval."
        hot = "Active host 192.168.1.105:1234 glimmer15."
        stale = "Old history entry " + ("x" * 180)
        mem_path = self.home / "memories" / "MEMORY.md"
        mem_path.write_text(f"{pinned}\n§\n{hot}\n§\n{stale}", encoding="utf-8")

        class _OkResp:
            status = 202
            def __enter__(self): return self
            def __exit__(self, *a): return False

        r = self.mod._compactor.compact_memory_file(
            self.home,
            lambda i, p: {"keep": [hot], "demote": [{"index": 0, "reason": "drop"}, {"index": 2, "reason": "old"}]},
            settings={"high_water_pct": 80, "target_pct": 50, "archive_mode": "hindsight"},
            hindsight_opener=lambda req, timeout=20.0: _OkResp(),
        )
        self.assertEqual(r["status"], "compacted")
        self.assertEqual(stat.S_IMODE(mem_path.stat().st_mode), 0o600)
        after = mem_path.read_text(encoding="utf-8")
        self.assertIn(pinned, after)
        self.assertNotIn(stale, after)

        # CAS abort on concurrent write
        mem_path.write_text(f"{hot}\n§\n{stale}", encoding="utf-8")
        def race_llm(i, p):
            mem_path.write_text(mem_path.read_text(encoding="utf-8") + "\n§\nconcurrent edit", encoding="utf-8")
            return {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]}

        aborted = self.mod._compactor.compact_memory_file(
            self.home, race_llm, settings={"high_water_pct": 50, "archive_mode": "none"}
        )
        self.assertEqual(aborted["status"], "aborted")
        self.assertEqual(aborted["reason"], "concurrent_write")

    def test_mg_03_archives_fail_closed_before_write(self) -> None:
        import io
        import urllib.error

        hot = "Active host"
        stale = "Old entry " + ("z" * 180)
        mem_text = f"{hot}\n§\n{stale}"
        mem_path = self.home / "memories" / "MEMORY.md"
        mem_path.write_text(mem_text, encoding="utf-8")

        def fail_opener(req, timeout=20.0):
            raise urllib.error.HTTPError(req.full_url, 500, "err", {}, io.BytesIO(b""))

        res = self.mod._compactor.compact_memory_file(
            self.home,
            lambda i, p: {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]},
            settings={"high_water_pct": 50, "archive_mode": "hindsight", "fail_closed": True},
            hindsight_opener=fail_opener,
        )
        self.assertEqual(res["status"], "refused")
        self.assertEqual(mem_path.read_text(encoding="utf-8"), mem_text)

    def test_mg_04_post_tool_trigger_cooldown_and_command(self) -> None:
        mem_path = self.home / "memories" / "MEMORY.md"
        mem_path.write_text("hello world", encoding="utf-8")
        started = threading.Event()
        orig_worker = self.mod._run_compact_worker
        try:
            def fake_worker(h, prof, settings, force):
                started.set()
                with self.mod._STATE_LOCK:
                    self.mod._IN_FLIGHT.discard(str(h.resolve()))

            self.mod._run_compact_worker = fake_worker
            self.mod._on_post_tool_call("memory", {"error": "would put memory at 310/300 chars"})
            self.assertTrue(started.wait(timeout=2.0))
            self.assertFalse(self.mod._maybe_schedule_compact("high_water", force=False))
            out = self.mod._handle_memory_guard_command("status")
            self.assertIn("**memory-guard**", out)
            self.assertIn("11/300 chars", out)
        finally:
            self.mod._run_compact_worker = orig_worker


if __name__ == "__main__":
    unittest.main()
