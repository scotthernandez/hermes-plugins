"""DRM-18 tests: pluggable Turn-1 classifier modes (heuristic/embedding/llm) + telemetry.

Covers the four required test areas:
- test_classifier_mode_selection: settings drive mode; unknown mode -> fallback llm with warning.
- test_heuristic_regex_tier: 119/120/121-char boundaries; multi-clause rejection; long-prompt guard.
- test_embedding_fallback: mocked :1236 timeout/error -> heuristic degrade; audit source recorded; turn not blocked.
- test_audit_sources: three source values emitted correctly.

Run with: /usr/bin/python3 -m unittest tests.test_drm_18_classifier_modes -v
"""

from __future__ import annotations

import importlib.util
import io
import json
import logging
import os
import socket
import sys
import tempfile
import types
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
PLUGIN_FILE = REPO_ROOT / "dynamic-request-modifier" / "__init__.py"


def _load_plugin(home: str):
    """Load the plugin module with hermes_constants stubbed to a temp home."""
    sys.modules["hermes_constants"] = types.SimpleNamespace(get_hermes_home=lambda: home)
    spec = importlib.util.spec_from_file_location("drm_test_module", str(PLUGIN_FILE))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _FakeResponse:
    """Minimal context-manager response for urlopen mocks."""

    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ClassifierModeSelectionTests(unittest.TestCase):
    """test_classifier_mode_selection: settings drive mode; unknown mode -> llm fallback."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self.drm = _load_plugin(self.home)

    def tearDown(self):
        self._tmp.cleanup()

    def test_settings_drive_mode(self):
        mode, effort = self.drm._resolve_classifier_settings(
            {"classifier_mode": "embedding", "default_turn1_effort": "low"}
        )
        self.assertEqual(mode, "embedding")
        self.assertEqual(effort, "low")

        mode, effort = self.drm._resolve_classifier_settings(
            {"classifier_mode": "heuristic", "default_turn1_effort": "high"}
        )
        self.assertEqual(mode, "heuristic")
        self.assertEqual(effort, "high")

    def test_defaults_when_settings_empty(self):
        mode, effort = self.drm._resolve_classifier_settings(None)
        self.assertEqual(mode, "llm")
        self.assertEqual(effort, "medium")

        mode, effort = self.drm._resolve_classifier_settings({})
        self.assertEqual(mode, "llm")
        self.assertEqual(effort, "medium")

    def test_unknown_mode_falls_back_to_llm_with_warning(self):
        with self.assertLogs("hermes.plugin.dynamic_request_modifier", level=logging.WARNING) as cm:
            mode, effort = self.drm._resolve_classifier_settings({"classifier_mode": "bogus"})
        self.assertEqual(mode, "llm")
        self.assertEqual(effort, "medium")
        self.assertTrue(any("unknown classifier_mode" in m for m in cm.output))

    def test_unknown_effort_falls_back_to_medium(self):
        with self.assertLogs("hermes.plugin.dynamic_request_modifier", level=logging.WARNING) as cm:
            mode, effort = self.drm._resolve_classifier_settings(
                {"classifier_mode": "heuristic", "default_turn1_effort": "ultra"}
            )
        self.assertEqual(mode, "heuristic")
        self.assertEqual(effort, "medium")
        self.assertTrue(any("unknown default_turn1_effort" in m for m in cm.output))

    def test_env_fallback_when_settings_missing(self):
        env = {
            "DYNAMIC_REQUEST_MODIFIER_CLASSIFIER_MODE": "embedding",
            "DYNAMIC_REQUEST_MODIFIER_DEFAULT_TURN1_EFFORT": "high",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            mode, effort = self.drm._resolve_classifier_settings(None)
        self.assertEqual(mode, "embedding")
        self.assertEqual(effort, "high")

    def test_settings_win_over_env(self):
        env = {"DYNAMIC_REQUEST_MODIFIER_CLASSIFIER_MODE": "embedding"}
        with mock.patch.dict(os.environ, env, clear=False):
            mode, _ = self.drm._resolve_classifier_settings({"classifier_mode": "heuristic"})
        self.assertEqual(mode, "heuristic")

    def test_classify_turn1_dispatches_by_mode(self):
        # heuristic mode: 0ms, source=heuristic
        effort, dt, source = self.drm._classify_turn1("git status", "heuristic", "medium")
        self.assertEqual(effort, "low")
        self.assertEqual(dt, 0.0)
        self.assertEqual(source, "heuristic")

        # unknown mode -> legacy llm path (classifier_endpoint); stub _classify_effort
        with mock.patch.object(self.drm, "_classify_effort", return_value=("high", 12.3)):
            effort, dt, source = self.drm._classify_turn1("design a system", "bogus", "medium")
        self.assertEqual(effort, "high")
        self.assertEqual(source, "classifier_endpoint")


class HeuristicRegexTierTests(unittest.TestCase):
    """test_heuristic_regex_tier: 119/120/121-char boundaries; multi-clause; long-prompt guard."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.drm = _load_plugin(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def _short_cmd(self, n: int) -> str:
        """Build a single-clause prompt starting with 'check' of exactly n chars."""
        base = "check the server health"
        assert len(base) < 120
        pad = " " + "x" * (n - len(base))
        return (base + pad)[:n]

    def test_119_chars_is_low(self):
        prompt = self._short_cmd(119)
        self.assertEqual(len(prompt), 119)
        self.assertEqual(self.drm._classify_heuristic(prompt, "medium"), "low")

    def test_120_chars_is_not_low(self):
        prompt = self._short_cmd(120)
        self.assertEqual(len(prompt), 120)
        self.assertEqual(self.drm._classify_heuristic(prompt, "medium"), "medium")

    def test_121_chars_is_not_low(self):
        prompt = self._short_cmd(121)
        self.assertEqual(len(prompt), 121)
        self.assertEqual(self.drm._classify_heuristic(prompt, "medium"), "medium")

    def test_multi_clause_rejected(self):
        # Single clause, short -> low
        self.assertEqual(self.drm._classify_heuristic("check the logs", "medium"), "low")
        # Multi-clause variants -> default (comma, semicolon, and/or/then/after/before)
        for prompt in (
            "check the logs, then report",
            "check the logs; then report",
            "check the logs and report",
            "check the logs or report",
            "check the logs then report",
            "check the logs after report",
            "check the logs before report",
        ):
            self.assertEqual(
                self.drm._classify_heuristic(prompt, "medium"),
                "medium",
                f"multi-clause prompt should not hit short-command tier: {prompt!r}",
            )

    def test_long_prompt_guard(self):
        # Long prompt starting with a short-command verb -> default (not low)
        long_prompt = "check " + "y" * 200
        self.assertEqual(self.drm._classify_heuristic(long_prompt, "medium"), "medium")

    def test_fast_path_and_bg_review(self):
        self.assertEqual(self.drm._classify_heuristic("hi", "medium"), "none")
        self.assertEqual(self.drm._classify_heuristic("status", "medium"), "none")
        # bg-review prompt prefix -> low
        self.assertEqual(
            self.drm._classify_heuristic("Review the conversation above and summarize", "medium"),
            "low",
        )

    def test_default_effort_respected(self):
        self.assertEqual(self.drm._classify_heuristic("refactor the auth subsystem", "high"), "high")
        self.assertEqual(self.drm._classify_heuristic("refactor the auth subsystem", ""), "medium")


class EmbeddingFallbackTests(unittest.TestCase):
    """test_embedding_fallback: mocked :1236 timeout/error -> heuristic degrade; audit recorded; turn not blocked."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self.drm = _load_plugin(self.home)

    def tearDown(self):
        self._tmp.cleanup()

    def _audit_entries(self):
        audit_file = Path(self.home) / "logs" / "dynamic_request_modifier_audit.jsonl"
        if not audit_file.exists():
            return []
        return [json.loads(line) for line in audit_file.read_text().splitlines() if line.strip()]

    def test_timeout_degrades_to_heuristic(self):
        with mock.patch.object(
            self.drm.urllib.request, "urlopen", side_effect=socket.timeout("timed out")
        ):
            effort, dt, source = self.drm._classify_embedding("refactor the whole codebase", "medium")
        self.assertEqual(source, "heuristic")
        self.assertEqual(effort, "medium")  # heuristic default for non-short prompt

    def test_connection_error_degrades_to_heuristic(self):
        with mock.patch.object(
            self.drm.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("connection refused"),
        ):
            effort, dt, source = self.drm._classify_embedding("git status", "medium")
        self.assertEqual(source, "heuristic")
        self.assertEqual(effort, "low")  # short-command tier hit

    def test_invalid_response_degrades(self):
        with mock.patch.object(
            self.drm.urllib.request, "urlopen", return_value=_FakeResponse(b"not json")
        ):
            effort, dt, source = self.drm._classify_embedding("some prompt", "medium")
        self.assertEqual(source, "heuristic")

    def test_audit_source_recorded_on_degrade(self):
        # Simulate the _on_llm_request flow: embedding mode, endpoint down -> audit source=heuristic
        with mock.patch.object(
            self.drm.urllib.request, "urlopen", side_effect=socket.timeout("timed out")
        ):
            effort, dt, source = self.drm._classify_turn1("refactor the whole codebase", "embedding", "medium")
        self.drm._log_triage("refactor the whole codebase", effort, dt, source, "sess-1")
        entries = self._audit_entries()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["source"], "heuristic")
        self.assertEqual(entries[0]["effort"], "medium")

    def test_turn_not_blocked_on_endpoint_failure(self):
        # Full _on_llm_request with embedding mode + dead endpoint must return a modified request.
        request = {
            "model": "hermes-code",
            "messages": [{"role": "user", "content": "refactor the whole codebase now"}],
        }
        context = {"provider": "local", "model": "hermes-code", "session_id": "s1", "turn_id": "t1"}
        with mock.patch.object(
            self.drm.urllib.request, "urlopen", side_effect=socket.timeout("timed out")
        ):
            with mock.patch.dict(
                os.environ, {"DYNAMIC_REQUEST_MODIFIER_CLASSIFIER_MODE": "embedding"}, clear=False
            ):
                result = self.drm._on_llm_request(request, **context)
        self.assertIsNotNone(result)
        self.assertIn("request", result)
        # Effort applied (medium default -> thinking_budget_tokens present for local provider)
        self.assertIn("extra_body", result["request"])


class AuditSourcesTests(unittest.TestCase):
    """test_audit_sources: three source values emitted correctly."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = self._tmp.name
        self.drm = _load_plugin(self.home)

    def tearDown(self):
        self._tmp.cleanup()

    def _audit_entries(self):
        audit_file = Path(self.home) / "logs" / "dynamic_request_modifier_audit.jsonl"
        if not audit_file.exists():
            return []
        return [json.loads(line) for line in audit_file.read_text().splitlines() if line.strip()]

    def test_heuristic_source(self):
        effort, dt, source = self.drm._classify_turn1("check the logs", "heuristic", "medium")
        self.drm._log_triage("check the logs", effort, dt, source, "s1")
        entries = self._audit_entries()
        self.assertEqual(entries[-1]["source"], "heuristic")
        self.assertEqual(entries[-1]["effort"], "low")

    def test_embedding_knn_source(self):
        # Mock a successful embedding response with a valid vector matching a centroid.
        centroids_file = self.drm.CENTROIDS_FILE
        if not centroids_file.exists():
            self.skipTest("triage_centroids.json not present")
        centroids_data = json.loads(centroids_file.read_text())
        # Use the first centroid's vector as the mock response (guarantees match).
        first_key = next(iter(centroids_data["centroids"]))
        vec = centroids_data["centroids"][first_key]
        payload = json.dumps({"data": [{"embedding": vec}]}).encode()
        with mock.patch.object(
            self.drm.urllib.request, "urlopen", return_value=_FakeResponse(payload)
        ):
            effort, dt, source = self.drm._classify_turn1("test prompt", "embedding", "medium")
        self.drm._log_triage("test prompt", effort, dt, source, "s1")
        entries = self._audit_entries()
        self.assertEqual(entries[-1]["source"], "embedding_knn")
        self.assertEqual(entries[-1]["effort"], first_key.lower())

    def test_classifier_endpoint_source(self):
        with mock.patch.object(self.drm, "_classify_effort", return_value=("high", 5.0)):
            effort, dt, source = self.drm._classify_turn1("design a system", "llm", "medium")
        self.drm._log_triage("design a system", effort, dt, source, "s1")
        entries = self._audit_entries()
        self.assertEqual(entries[-1]["source"], "classifier_endpoint")
        self.assertEqual(entries[-1]["effort"], "high")

    def test_audit_entry_schema(self):
        self.drm._log_triage("test prompt", "low", 1.23, "heuristic", "sess-x")
        entries = self._audit_entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertIn("timestamp", entry)
        self.assertEqual(entry["session_id"], "sess-x")
        self.assertEqual(entry["prompt"], "test prompt")
        self.assertEqual(entry["effort"], "low")
        self.assertEqual(entry["latency_ms"], 1.23)
        self.assertEqual(entry["source"], "heuristic")


if __name__ == "__main__":
    unittest.main()