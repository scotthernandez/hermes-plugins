"""DRM-12 tests: effort remapping cache TTL expiration with manual-entry exemption.

Covers: auto-entry expiration, manual-entry exemption, boundary conditions,
malformed cache files/entries, audit logging on expiry, TTL env parsing, and
_apply_remap_cache interaction with expired entries.

Verified against the real implementation in dynamic-request-modifier/__init__.py:
- Cache file: $HERMES_HOME/cache/effort_remap.json (or DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_PATH)
- Format: {normalized_model: {"mappings": {from: to}, "manual": bool, "reasoning_level": str, "created_at": float}}
- Expiry: (now - created_at) > EFFORT_CACHE_TTL (strictly greater); manual entries exempt
- Audit event: "effort_remap_ttl_expiry" with expired=sorted list, count
- Time is mocked by replacing the module-level `time` reference with a fake clock.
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
from unittest import mock


def _load_plugin(home: Path, name: str = "drm_ttl_under_test"):
    plugin_dir = Path(__file__).resolve().parents[1] / "dynamic-request-modifier"
    spec = importlib.util.spec_from_file_location(name, plugin_dir / "__init__.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["hermes_constants"] = cast(types.ModuleType, types.SimpleNamespace(get_hermes_home=lambda: str(home)))
    spec.loader.exec_module(module)
    return module


class FakeClock:
    """Minimal stand-in for the `time` module with a controllable clock."""

    def __init__(self, start: float = 1_700_000_000.0):
        self.now = start

    def time(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class Drm12TtlExpirationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.mod = _load_plugin(self.home)
        self.cache_path = self.home / "cache" / "effort_remap.json"
        self.audit_path = self.home / "logs" / "dynamic_request_modifier_audit.jsonl"
        self.clock = FakeClock()
        # Inject the fake clock into the plugin module namespace (isolated per test).
        self.mod.time = self.clock  # type: ignore[attr-defined]

    def tearDown(self) -> None:
        sys.modules.pop("hermes_constants", None)
        self._tmp.cleanup()

    def _write_cache(self, entries: dict) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps(entries), encoding="utf-8")

    def _read_cache(self) -> dict:
        if not self.cache_path.exists():
            return {}
        return json.loads(self.cache_path.read_text(encoding="utf-8"))

    def _audit_events(self) -> list[dict]:
        if not self.audit_path.exists():
            return []
        return [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()]

    def _auto_entry(self, created_at: float | str | None = None, **extra) -> dict:
        entry = {"mappings": {"high": "medium"}, "manual": False, "reasoning_level": "high"}
        if created_at is not None:
            entry["created_at"] = created_at
        entry.update(extra)
        return entry

    # --- expiration ---------------------------------------------------------

    def test_auto_entry_expires_after_ttl(self) -> None:
        self._write_cache({"qwen4-35b": self._auto_entry(self.clock.time())})
        self.clock.advance(self.mod.EFFORT_CACHE_TTL + 1)
        entries = self.mod._load_remap_cache()
        self.assertEqual(entries, {})
        # Expired entry is purged from disk, not just filtered in memory.
        self.assertEqual(self._read_cache(), {})

    def test_auto_entry_survives_before_ttl(self) -> None:
        self._write_cache({"qwen4-35b": self._auto_entry(self.clock.time())})
        self.clock.advance(self.mod.EFFORT_CACHE_TTL - 60)
        entries = self.mod._load_remap_cache()
        self.assertIn("qwen4-35b", entries)

    def test_ttl_boundary_exactly_at_ttl_is_kept(self) -> None:
        """Expiry uses strict >: age == TTL is NOT expired."""
        self._write_cache({"qwen4-35b": self._auto_entry(self.clock.time())})
        self.clock.advance(self.mod.EFFORT_CACHE_TTL)
        entries = self.mod._load_remap_cache()
        self.assertIn("qwen4-35b", entries)

    def test_ttl_boundary_one_second_past_is_expired(self) -> None:
        self._write_cache({"qwen4-35b": self._auto_entry(self.clock.time())})
        self.clock.advance(self.mod.EFFORT_CACHE_TTL + 1)
        entries = self.mod._load_remap_cache()
        self.assertEqual(entries, {})

    def test_manual_entry_never_expires(self) -> None:
        self._write_cache(
            {
                "qwen4-35b": {
                    "mappings": {"high": "low"},
                    "manual": True,
                    "reasoning_level": "high",
                    "created_at": self.clock.time(),
                }
            }
        )
        # Far beyond any TTL.
        self.clock.advance(self.mod.EFFORT_CACHE_TTL * 100)
        entries = self.mod._load_remap_cache()
        self.assertIn("qwen4-35b", entries)
        self.assertTrue(entries["qwen4-35b"]["manual"])

    def test_manual_exempt_mixed_with_expired_auto(self) -> None:
        """Expiry purges auto entries but keeps manual ones in the same file."""
        self._write_cache(
            {
                "qwen4-35b": self._auto_entry(self.clock.time()),
                "swift-large": {
                    "mappings": {"high": "low"},
                    "manual": True,
                    "reasoning_level": "high",
                    "created_at": self.clock.time(),
                },
            }
        )
        self.clock.advance(self.mod.EFFORT_CACHE_TTL + 1)
        entries = self.mod._load_remap_cache()
        self.assertNotIn("qwen4-35b", entries)
        self.assertIn("swift-large", entries)

    def test_entry_without_created_at_is_treated_as_expired(self) -> None:
        """Missing created_at -> age is infinite -> expired (fail-safe)."""
        self._write_cache({"qwen4-35b": self._auto_entry()})
        entries = self.mod._load_remap_cache()
        self.assertEqual(entries, {})

    def test_entry_with_invalid_created_at_is_treated_as_expired(self) -> None:
        self._write_cache({"qwen4-35b": self._auto_entry("not-a-number")})
        entries = self.mod._load_remap_cache()
        self.assertEqual(entries, {})

    def test_expiry_writes_audit_event(self) -> None:
        self._write_cache(
            {
                "qwen4-35b": self._auto_entry(self.clock.time()),
                "swift-large": self._auto_entry(self.clock.time()),
            }
        )
        self.clock.advance(self.mod.EFFORT_CACHE_TTL + 1)
        self.mod._load_remap_cache()
        events = self._audit_events()
        expiry = [e for e in events if e.get("event") == "effort_remap_ttl_expiry"]
        self.assertEqual(len(expiry), 1)
        self.assertEqual(sorted(expiry[0]["expired"]), ["qwen4-35b", "swift-large"])
        self.assertEqual(expiry[0]["count"], 2)
        self.assertIn("timestamp", expiry[0])

    def test_no_audit_event_when_nothing_expires(self) -> None:
        self._write_cache({"qwen4-35b": self._auto_entry(self.clock.time())})
        self.mod._load_remap_cache()
        self.assertEqual(self._audit_events(), [])

    # --- malformed cache handling -------------------------------------------

    def test_missing_cache_file_returns_empty(self) -> None:
        result = self.mod._load_remap_cache()
        self.assertEqual(result, {})
        # Missing file is not created by a read.
        self.assertFalse(self.cache_path.exists())

    def test_corrupt_json_file_returns_empty(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text("{not json at all", encoding="utf-8")
        result = self.mod._load_remap_cache()
        self.assertEqual(result, {})

    def test_non_dict_top_level_returns_empty(self) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.cache_path.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        result = self.mod._load_remap_cache()
        self.assertEqual(result, {})

    def test_non_dict_entries_are_dropped(self) -> None:
        self._write_cache(
            {
                "qwen4-35b": self._auto_entry(self.clock.time()),
                "bad-entry": "not-a-dict",
                "bad-entry2": 42,
            }
        )
        entries = self.mod._load_remap_cache()
        self.assertIn("qwen4-35b", entries)
        self.assertNotIn("bad-entry", entries)
        self.assertNotIn("bad-entry2", entries)

    def test_entries_without_mappings_are_kept(self) -> None:
        """_load_remap_cache only validates dict-ness; entries lacking mappings survive."""
        self._write_cache({"qwen4-35b": {"manual": False, "created_at": self.clock.time()}})
        entries = self.mod._load_remap_cache()
        self.assertIn("qwen4-35b", entries)
        self.assertNotIn("mappings", entries["qwen4-35b"])

    # --- recording and manual override ---------------------------------------

    def test_record_remap_stamps_created_at_and_normalizes_model(self) -> None:
        self.mod._record_remap("anthropic/qwen4-35b", "high", "medium")
        entries = self.mod._load_remap_cache()
        self.assertIn("qwen4-35b", entries)
        entry = entries["qwen4-35b"]
        self.assertEqual(entry["created_at"], self.clock.time())
        self.assertEqual(entry["mappings"], {"high": "medium"})
        self.assertFalse(entry["manual"])

    def test_manual_entry_survives_auto_overwrite_for_same_model(self) -> None:
        """A manual entry's manual flag is not cleared by a later auto observation."""
        self.mod._record_remap("qwen4-35b", "high", "low", manual=True)
        self.mod._record_remap("qwen4-35b", "high", "medium")
        entries = self.mod._load_remap_cache()
        entry = entries["qwen4-35b"]
        self.assertTrue(entry["manual"])
        # Auto observation updates the mapping for the same from_level.
        self.assertEqual(entry["mappings"], {"high": "medium"})

    def test_auto_entry_is_overwritten_by_later_auto(self) -> None:
        self.mod._record_remap("qwen4-35b", "high", "medium")
        self.clock.advance(10)
        self.mod._record_remap("qwen4-35b", "high", "low")
        entries = self.mod._load_remap_cache()
        entry = entries["qwen4-35b"]
        self.assertEqual(entry["mappings"], {"high": "low"})
        self.assertEqual(entry["created_at"], self.clock.time())

    # --- TTL env parsing -------------------------------------------------------

    def test_ttl_env_override_is_respected(self) -> None:
        with mock.patch.dict("os.environ", {"DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_TTL": "60"}):
            mod2 = _load_plugin(self.home, name="drm_ttl_env")
            self.assertEqual(mod2.EFFORT_CACHE_TTL, 60)

    def test_invalid_ttl_env_falls_back_to_default(self) -> None:
        with mock.patch.dict("os.environ", {"DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_TTL": "not-a-number"}):
            mod2 = _load_plugin(self.home, name="drm_ttl_bad_env")
            self.assertEqual(mod2.EFFORT_CACHE_TTL, 3600)

    def test_zero_ttl_env_is_accepted(self) -> None:
        """TTL=0 is a valid int; entries with age > 0 expire immediately."""
        with mock.patch.dict("os.environ", {"DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_TTL": "0"}):
            mod2 = _load_plugin(self.home, name="drm_ttl_zero_env")
            self.assertEqual(mod2.EFFORT_CACHE_TTL, 0)
            mod2.time = self.clock  # type: ignore[attr-defined]
            self._write_cache({"qwen4-35b": self._auto_entry(self.clock.time())})
            self.clock.advance(1)
            entries = mod2._load_remap_cache()
            self.assertEqual(entries, {})

    # --- _apply_remap_cache interaction ----------------------------------------

    def test_apply_remap_cache_ignores_expired_auto_entry(self) -> None:
        self._write_cache({"qwen4-35b": self._auto_entry(self.clock.time())})
        self.clock.advance(self.mod.EFFORT_CACHE_TTL + 1)
        result = self.mod._apply_remap_cache("qwen4-35b", "high")
        self.assertEqual(result, "high")

    def test_apply_remap_cache_uses_manual_entry(self) -> None:
        self._write_cache(
            {
                "qwen4-35b": {
                    "mappings": {"high": "low"},
                    "manual": True,
                    "reasoning_level": "high",
                    "created_at": self.clock.time(),
                }
            }
        )
        self.clock.advance(self.mod.EFFORT_CACHE_TTL * 100)
        result = self.mod._apply_remap_cache("qwen4-35b", "high")
        self.assertEqual(result, "low")

    def test_clear_remap_cache_empties_file_and_audits(self) -> None:
        self._write_cache(
            {
                "qwen4-35b": self._auto_entry(self.clock.time()),
                "swift-large": {
                    "mappings": {"high": "low"},
                    "manual": True,
                    "reasoning_level": "high",
                    "created_at": self.clock.time(),
                },
            }
        )
        removed = self.mod._clear_remap_cache()
        self.assertEqual(removed, 2)
        self.assertEqual(self._read_cache(), {})
        events = [e for e in self._audit_events() if e.get("event") == "effort_remap_reset"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["removed"], 2)


if __name__ == "__main__":
    unittest.main()