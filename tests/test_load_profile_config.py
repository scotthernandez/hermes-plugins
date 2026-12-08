"""DRM-15 tests: _load_profile_config() — mtime_ns cache, channel overrides, degradation.

Verified against the real implementation in dynamic-request-modifier/__init__.py:
- _load_profile_config(context) -> (pinned_reasoning_effort, plugin_settings)
- Cached by config.yaml mtime_ns in _PROFILE_CONFIG_CACHE (keyed by path);
  a changed mtime re-parses on the next call without a gateway reload.
- ``channels.<name>`` overrides deep-merge over base settings (channel wins;
  the ``channels`` key is stripped from the returned settings).
- Missing/absent settings degrade to an empty dict; never raises.
- Channel resolution: platform == "cron" or a cron session/task id pattern
  resolves to the "cron" channel; otherwise the platform name is the key.

The pinned-effort bypass (DRM-16) and gate-hint emission (DRM-17) contracts
are covered by tests/test_drm_16_pinned_stage2_bypass.py and
tests/test_drm_17_stage1_injection.py respectively.
"""

from __future__ import annotations

import importlib.util
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from typing import cast

_PLUGIN_INIT = Path(__file__).resolve().parents[1] / "dynamic-request-modifier" / "__init__.py"


def _load_plugin(home: Path, name: str = "drm_under_test_15"):
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_INIT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["hermes_constants"] = cast(
        types.ModuleType, types.SimpleNamespace(get_hermes_home=lambda: str(home))
    )
    spec.loader.exec_module(module)
    return module


BASE_CONFIG = """\
agent:
  reasoning_effort: high
plugins:
  entries:
    dynamic-request-modifier:
      settings:
        temperature: 0.7
        top_k: 40
        channels:
          cron:
            temperature: 0.1
            top_k: 8
          telegram:
            temperature: 0.3
"""


class LoadProfileConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.cfg = self.home / "config.yaml"
        self.cfg.write_text(BASE_CONFIG, encoding="utf-8")
        self.mod = _load_plugin(self.home)

    def tearDown(self) -> None:
        sys.modules.pop("hermes_constants", None)
        self._tmp.cleanup()

    # ------------------------------------------------------------------ #
    # Baseline parsing
    # ------------------------------------------------------------------ #

    def test_base_settings_parsed_and_channels_stripped(self) -> None:
        pinned, settings = self.mod._load_profile_config()
        self.assertEqual(pinned, "high")
        self.assertEqual(settings["temperature"], 0.7)
        self.assertEqual(settings["top_k"], 40)
        # The channels block itself is never part of the returned settings.
        self.assertNotIn("channels", settings)

    # ------------------------------------------------------------------ #
    # mtime_ns cache invalidation
    # ------------------------------------------------------------------ #

    def test_mtime_ns_cache_hit_returns_same_object(self) -> None:
        first_pinned, first = self.mod._load_profile_config()
        second_pinned, second = self.mod._load_profile_config()
        self.assertEqual((first_pinned, first), (second_pinned, second))
        # Same mtime_ns -> cache hit: the cached (pinned, settings) tuple is
        # served without re-parsing (the returned settings dict is rebuilt
        # channel-free each call, so compare by value, not identity).
        key = str(self.cfg)
        self.assertIn(key, self.mod._PROFILE_CONFIG_CACHE)
        cached_mtime, (cached_pinned, cached_base) = self.mod._PROFILE_CONFIG_CACHE[key]
        self.assertEqual(cached_mtime, self.cfg.stat().st_mtime_ns)
        self.assertEqual(cached_pinned, first_pinned)
        # Cached base settings include the channels block; the returned dict strips it.
        self.assertEqual(
            {k: v for k, v in cached_base.items() if k != "channels"}, first
        )

    def test_mtime_change_invalidates_cache(self) -> None:
        pinned, settings = self.mod._load_profile_config()
        self.assertEqual(pinned, "high")
        self.assertEqual(settings["temperature"], 0.7)

        # Rewrite with different values and force a distinct mtime_ns.
        self.cfg.write_text(
            "agent:\n  reasoning_effort: low\n"
            "plugins:\n  entries:\n    dynamic-request-modifier:\n"
            "      settings:\n        temperature: 0.2\n",
            encoding="utf-8",
        )
        stat = self.cfg.stat()
        os.utime(self.cfg, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))

        pinned2, settings2 = self.mod._load_profile_config()
        self.assertEqual(pinned2, "low")
        self.assertEqual(settings2["temperature"], 0.2)
        self.assertNotIn("top_k", settings2)

    def test_cache_survives_without_mtime_change(self) -> None:
        # Parse once, then mutate the file content WITHOUT touching mtime_ns:
        # the cache must still serve the stale (cached) values.
        self.mod._load_profile_config()
        original_mtime_ns = self.cfg.stat().st_mtime_ns
        self.cfg.write_text("agent:\n  reasoning_effort: low\n", encoding="utf-8")
        os.utime(self.cfg, ns=(original_mtime_ns, original_mtime_ns))  # restore mtime
        pinned, settings = self.mod._load_profile_config()
        self.assertEqual(pinned, "high")  # cached, not re-parsed
        self.assertEqual(settings["temperature"], 0.7)

    # ------------------------------------------------------------------ #
    # channels.<name> overrides
    # ------------------------------------------------------------------ #

    def test_channel_override_deep_merged_over_base(self) -> None:
        pinned, settings = self.mod._load_profile_config({"platform": "telegram"})
        self.assertEqual(pinned, "high")
        self.assertEqual(settings["temperature"], 0.3)  # channel wins
        self.assertEqual(settings["top_k"], 40)  # base value preserved
        self.assertNotIn("channels", settings)

    def test_cron_platform_resolves_cron_channel(self) -> None:
        pinned, settings = self.mod._load_profile_config({"platform": "cron"})
        self.assertEqual(settings["temperature"], 0.1)
        self.assertEqual(settings["top_k"], 8)

    def test_cron_session_id_resolves_cron_channel(self) -> None:
        _, settings = self.mod._load_profile_config({"session_id": "cron_abc123"})
        self.assertEqual(settings["temperature"], 0.1)
        _, settings = self.mod._load_profile_config({"task_id": "task-cron-42"})
        self.assertEqual(settings["temperature"], 0.1)

    def test_unknown_channel_falls_back_to_base(self) -> None:
        _, settings = self.mod._load_profile_config({"platform": "discord"})
        self.assertEqual(settings["temperature"], 0.7)
        self.assertEqual(settings["top_k"], 40)

    def test_no_context_uses_base_settings(self) -> None:
        _, settings = self.mod._load_profile_config()
        self.assertEqual(settings["temperature"], 0.7)

    def test_nested_channel_override_merges_recursively(self) -> None:
        self.cfg.write_text(
            "agent:\n  reasoning_effort: ''\n"
            "plugins:\n  entries:\n    dynamic-request-modifier:\n"
            "      settings:\n        gate:\n          x_priority: normal\n"
            "          cache_prompt: true\n"
            "        channels:\n          cron:\n            gate:\n              x_priority: bulk\n",
            encoding="utf-8",
        )
        self.mod._PROFILE_CONFIG_CACHE.clear()
        _, settings = self.mod._load_profile_config({"platform": "cron"})
        self.assertEqual(settings["gate"]["x_priority"], "bulk")
        self.assertTrue(settings["gate"]["cache_prompt"])  # base sub-key preserved

    # ------------------------------------------------------------------ #
    # Degradation: missing settings never raise
    # ------------------------------------------------------------------ #

    def test_missing_settings_block_yields_empty_dict(self) -> None:
        self.cfg.write_text("agent:\n  reasoning_effort: high\n", encoding="utf-8")
        self.mod._PROFILE_CONFIG_CACHE.clear()
        pinned, settings = self.mod._load_profile_config()
        self.assertEqual(pinned, "high")
        self.assertEqual(settings, {})

    def test_missing_config_file_yields_empty_tuple(self) -> None:
        self.cfg.unlink()
        self.mod._PROFILE_CONFIG_CACHE.clear()
        pinned, settings = self.mod._load_profile_config()
        self.assertEqual(pinned, "")
        self.assertEqual(settings, {})

    def test_malformed_yaml_falls_back_without_raising(self) -> None:
        # Line-by-line fallback parser still extracts the pinned effort.
        self.cfg.write_text(
            "agent:\n  reasoning_effort: medium\nthis is not: [valid yaml\n",
            encoding="utf-8",
        )
        self.mod._PROFILE_CONFIG_CACHE.clear()
        pinned, settings = self.mod._load_profile_config()
        self.assertEqual(pinned, "medium")
        self.assertEqual(settings, {})

    def test_empty_config_file_yields_empty_tuple(self) -> None:
        self.cfg.write_text("", encoding="utf-8")
        self.mod._PROFILE_CONFIG_CACHE.clear()
        pinned, settings = self.mod._load_profile_config()
        self.assertEqual(pinned, "")
        self.assertEqual(settings, {})

    def test_settings_wrong_type_degrades_to_empty(self) -> None:
        self.cfg.write_text(
            "agent:\n  reasoning_effort: high\n"
            "plugins:\n  entries:\n    dynamic-request-modifier:\n"
            "      settings: not-a-dict\n",
            encoding="utf-8",
        )
        self.mod._PROFILE_CONFIG_CACHE.clear()
        pinned, settings = self.mod._load_profile_config()
        self.assertEqual(pinned, "high")
        self.assertEqual(settings, {})


if __name__ == "__main__":
    unittest.main()