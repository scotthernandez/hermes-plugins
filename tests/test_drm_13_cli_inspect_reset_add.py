"""DRM-13 tests: CLI commands inspect, reset, and add for the effort remapping cache.

Verified against the real implementation in dynamic-request-modifier/cli.py:
- cmd_inspect(plugin, as_json) -> int (formatted or JSON output)
- cmd_reset(plugin) -> int (reports removed count)
- cmd_add(plugin, model, from_level, to_level) -> int (validates effort levels)
- main(argv) dispatches subcommands; argparse requires a subcommand.

The plugin module is loaded fresh per test with an isolated HERMES_HOME and
DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_PATH so no state leaks between tests.
"""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tempfile
import time
import types
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import cast
from unittest import mock

_CLI_PATH = Path(__file__).resolve().parents[1] / "dynamic-request-modifier" / "cli.py"
_PLUGIN_INIT = Path(__file__).resolve().parents[1] / "dynamic-request-modifier" / "__init__.py"


def _load_cli():
    spec = importlib.util.spec_from_file_location("drm_cli_under_test", _CLI_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_plugin(home: Path, cache_path: Path, name: str = "drm_cli_plugin"):
    spec = importlib.util.spec_from_file_location(name, _PLUGIN_INIT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["hermes_constants"] = cast(types.ModuleType, types.SimpleNamespace(get_hermes_home=lambda: str(home)))
    with mock.patch.dict(
        "os.environ",
        {
            "DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_PATH": str(cache_path),
        },
    ):
        spec.loader.exec_module(module)
    return module


class Drm13CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.cache_path = self.home / "cache" / "effort_remap.json"
        self.audit_path = self.home / "logs" / "dynamic_request_modifier_audit.jsonl"
        self.mod = _load_plugin(self.home, self.cache_path)
        self.cli = _load_cli()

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

    def _run(self, fn, *args, **kwargs) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = fn(*args, **kwargs)
        return rc, out.getvalue(), err.getvalue()

    # --- inspect ---------------------------------------------------------------

    def test_inspect_empty_cache(self) -> None:
        rc, out, _ = self._run(self.cli.cmd_inspect, self.mod)
        self.assertEqual(rc, 0)
        self.assertIn("Effort remapping cache is empty.", out)
        self.assertIn(str(self.cache_path), out)

    def test_inspect_formatted_output(self) -> None:
        self._write_cache(
            {
                "qwen4-35b": {
                    "mappings": {"high": "medium"},
                    "manual": False,
                    "reasoning_level": "high",
                    "created_at": time.time(),
                }
            }
        )
        rc, out, _ = self._run(self.cli.cmd_inspect, self.mod)
        self.assertEqual(rc, 0)
        self.assertIn("Effort remapping cache (1 entries)", out)
        self.assertIn("qwen4-35b", out)
        self.assertIn("[auto]", out)
        self.assertIn("reasoning_level: high", out)
        self.assertIn("high -> medium", out)
        self.assertIn("TTL:", out)

    def test_inspect_shows_manual_origin(self) -> None:
        self._write_cache(
            {
                "swift-large": {
                    "mappings": {"high": "low"},
                    "manual": True,
                    "reasoning_level": "high",
                    "created_at": time.time(),
                }
            }
        )
        rc, out, _ = self._run(self.cli.cmd_inspect, self.mod)
        self.assertEqual(rc, 0)
        self.assertIn("[manual]", out)

    def test_inspect_json_output_is_valid_json(self) -> None:
        entries = {
            "qwen4-35b": {
                "mappings": {"high": "medium"},
                "manual": False,
                "reasoning_level": "high",
                "created_at": time.time(),
            }
        }
        self._write_cache(entries)
        rc, out, _ = self._run(self.cli.cmd_inspect, self.mod, as_json=True)
        self.assertEqual(rc, 0)
        parsed = json.loads(out)
        self.assertEqual(parsed, entries)

    def test_inspect_json_empty_cache(self) -> None:
        rc, out, _ = self._run(self.cli.cmd_inspect, self.mod, as_json=True)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out), {})

    def test_inspect_skips_non_dict_entries(self) -> None:
        self._write_cache({"bad": "not-a-dict", "good": {"mappings": {"high": "low"}, "manual": True, "reasoning_level": "high", "created_at": time.time()}})
        rc, out, _ = self._run(self.cli.cmd_inspect, self.mod)
        self.assertEqual(rc, 0)
        self.assertIn("good", out)
        self.assertNotIn("bad", out)

    # --- reset -------------------------------------------------------------------

    def test_reset_with_entries(self) -> None:
        self._write_cache(
            {
                "qwen4-35b": {"mappings": {"high": "medium"}, "manual": False, "reasoning_level": "high", "created_at": time.time()},
                "swift-large": {"mappings": {"high": "low"}, "manual": True, "reasoning_level": "high", "created_at": time.time()},
            }
        )
        rc, out, _ = self._run(self.cli.cmd_reset, self.mod)
        self.assertEqual(rc, 0)
        self.assertIn("Removed 2", out)
        self.assertEqual(self._read_cache(), {})

    def test_reset_empty_cache(self) -> None:
        rc, out, _ = self._run(self.cli.cmd_reset, self.mod)
        self.assertEqual(rc, 0)
        self.assertIn("Cache already empty", out)

    def test_reset_audits_removal(self) -> None:
        self._write_cache({"qwen4-35b": {"mappings": {"high": "medium"}, "manual": False, "reasoning_level": "high", "created_at": time.time()}})
        self._run(self.cli.cmd_reset, self.mod)
        events = [json.loads(line) for line in self.audit_path.read_text(encoding="utf-8").splitlines()]
        reset_events = [e for e in events if e.get("event") == "effort_remap_reset"]
        self.assertEqual(len(reset_events), 1)
        self.assertEqual(reset_events[0]["removed"], 1)

    # --- add ---------------------------------------------------------------------

    def test_add_valid_manual_override(self) -> None:
        rc, out, _ = self._run(self.cli.cmd_add, self.mod, "qwen4-35b", "high", "medium")
        self.assertEqual(rc, 0)
        self.assertIn("Added manual override: qwen4-35b high -> medium", out)
        self.assertIn("manual: True (TTL-exempt)", out)
        entries = self._read_cache()
        self.assertIn("qwen4-35b", entries)
        entry = entries["qwen4-35b"]
        self.assertTrue(entry["manual"])
        self.assertEqual(entry["mappings"], {"high": "medium"})
        self.assertEqual(entry["reasoning_level"], "high")

    def test_add_normalizes_model_name(self) -> None:
        rc, out, _ = self._run(self.cli.cmd_add, self.mod, "anthropic/qwen4-35b", "high", "medium")
        self.assertEqual(rc, 0)
        self.assertIn("qwen4-35b", out)
        entries = self._read_cache()
        self.assertIn("qwen4-35b", entries)
        self.assertNotIn("anthropic/qwen4-35b", entries)

    def test_add_case_insensitive_levels(self) -> None:
        rc, _out, _ = self._run(self.cli.cmd_add, self.mod, "qwen4-35b", "HIGH", "Medium")
        self.assertEqual(rc, 0)
        entries = self._read_cache()
        self.assertEqual(entries["qwen4-35b"]["mappings"], {"high": "medium"})

    def test_add_invalid_from_level(self) -> None:
        rc, _, err = self._run(self.cli.cmd_add, self.mod, "qwen4-35b", "ultra", "medium")
        self.assertEqual(rc, 2)
        self.assertIn("invalid 'from' effort level", err)
        self.assertEqual(self._read_cache(), {})

    def test_add_invalid_to_level(self) -> None:
        rc, _, err = self._run(self.cli.cmd_add, self.mod, "qwen4-35b", "high", "turbo")
        self.assertEqual(rc, 2)
        self.assertIn("invalid 'to' effort level", err)
        self.assertEqual(self._read_cache(), {})

    def test_add_empty_model(self) -> None:
        rc, _, err = self._run(self.cli.cmd_add, self.mod, "", "high", "medium")
        self.assertEqual(rc, 2)
        self.assertIn("model must not be empty", err)

    def test_add_multiple_errors_reported(self) -> None:
        rc, _, err = self._run(self.cli.cmd_add, self.mod, "", "ultra", "turbo")
        self.assertEqual(rc, 2)
        self.assertIn("model must not be empty", err)
        self.assertIn("invalid 'from' effort level", err)
        self.assertIn("invalid 'to' effort level", err)

    def test_add_manual_entry_is_ttl_exempt(self) -> None:
        """A manual entry added via CLI survives far beyond the TTL."""
        self._run(self.cli.cmd_add, self.mod, "qwen4-35b", "high", "medium")
        # Simulate time passing beyond TTL by rewriting created_at to the past.
        entries = self._read_cache()
        entries["qwen4-35b"]["created_at"] = 1_000_000_000.0
        self.cache_path.write_text(json.dumps(entries), encoding="utf-8")
        loaded = self.mod._load_remap_cache()
        self.assertIn("qwen4-35b", loaded)

    # --- main() dispatch ----------------------------------------------------------

    def test_main_inspect(self) -> None:
        self._write_cache({"qwen4-35b": {"mappings": {"high": "medium"}, "manual": False, "reasoning_level": "high", "created_at": time.time()}})
        with mock.patch.object(self.cli, "_load_plugin", return_value=self.mod):
            rc, out, _ = self._run(self.cli.main, ["inspect"])
        self.assertEqual(rc, 0)
        self.assertIn("qwen4-35b", out)

    def test_main_inspect_json(self) -> None:
        self._write_cache({"qwen4-35b": {"mappings": {"high": "medium"}, "manual": False, "reasoning_level": "high", "created_at": time.time()}})
        with mock.patch.object(self.cli, "_load_plugin", return_value=self.mod):
            rc, out, _ = self._run(self.cli.main, ["inspect", "--json"])
        self.assertEqual(rc, 0)
        self.assertIn("qwen4-35b", json.loads(out))

    def test_main_reset(self) -> None:
        self._write_cache({"qwen4-35b": {"mappings": {"high": "medium"}, "manual": False, "reasoning_level": "high", "created_at": time.time()}})
        with mock.patch.object(self.cli, "_load_plugin", return_value=self.mod):
            rc, out, _ = self._run(self.cli.main, ["reset"])
        self.assertEqual(rc, 0)
        self.assertIn("Removed 1", out)

    def test_main_add(self) -> None:
        with mock.patch.object(self.cli, "_load_plugin", return_value=self.mod):
            rc, out, _ = self._run(self.cli.main, ["add", "qwen4-35b", "high", "medium"])
        self.assertEqual(rc, 0)
        self.assertIn("Added manual override", out)

    def test_main_add_invalid_exits_2(self) -> None:
        with mock.patch.object(self.cli, "_load_plugin", return_value=self.mod):
            rc, _, err = self._run(self.cli.main, ["add", "qwen4-35b", "bad", "medium"])
        self.assertEqual(rc, 2)
        self.assertIn("invalid", err)

    def test_main_no_subcommand_exits_2(self) -> None:
        with self.assertRaises(SystemExit) as ctx, mock.patch.object(self.cli, "_load_plugin", return_value=self.mod):
            self.cli.main([])
        self.assertEqual(ctx.exception.code, 2)

    def test_main_unknown_subcommand_exits_2(self) -> None:
        with self.assertRaises(SystemExit) as ctx, mock.patch.object(self.cli, "_load_plugin", return_value=self.mod):
            self.cli.main(["frobnicate"])
        self.assertEqual(ctx.exception.code, 2)


if __name__ == "__main__":
    unittest.main()