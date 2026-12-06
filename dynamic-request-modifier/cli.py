"""DRM-13: CLI for manual effort remapping cache inspection and control.

Provides ``inspect``, ``reset``, and ``add`` subcommands for the persistent effort
remapping cache stored at ``$HERMES_HOME/cache/effort_remap.json`` (or
``DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_PATH``).

Usage (from the repository root or the plugin directory)::

    python -m dynamic_request_modifier.cli inspect
    python -m dynamic_request_modifier.cli reset
    python -m dynamic_request_modifier.cli add <model> <from_level> <to_level>

The ``hermes drm <subcommand>`` form in the spec is the intended user-facing
invocation; this module is the implementation behind it. Slash-command integration
(``/drm inspect`` etc.) is not supported by Hermes core, so the CLI is the only
interface for manual cache control (see SPEC.md DRM-13).
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

# The plugin package directory uses a hyphenated name (``dynamic-request-modifier``)
# which is not a valid Python identifier, so load ``__init__.py`` by file path.
_PLUGIN_INIT = Path(__file__).resolve().parent / "__init__.py"


def _load_plugin():
    """Import the plugin's ``__init__.py`` by path and return the module object."""
    spec = importlib.util.spec_from_file_location("dynamic_request_modifier", _PLUGIN_INIT)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load plugin module from {_PLUGIN_INIT}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["dynamic_request_modifier"] = module
    spec.loader.exec_module(module)
    return module


def _fmt_age(created_at: Any) -> str:
    """Human-readable age for a ``created_at`` unix timestamp."""
    import time

    if not isinstance(created_at, (int, float)):
        return "unknown"
    delta = max(0.0, time.time() - float(created_at))
    if delta < 60:
        return f"{int(delta)}s ago"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{delta / 3600:.1f}h ago"
    return f"{delta / 86400:.1f}d ago"


def cmd_inspect(plugin, as_json: bool = False) -> int:
    """Print the effort remapping cache with full metadata. Returns a process exit code."""
    cache: Dict[str, Any] = plugin._load_remap_cache()
    if as_json:
        print(json.dumps(cache, indent=2, sort_keys=True))
        return 0

    if not cache:
        print("Effort remapping cache is empty.")
        print(f"Cache file: {plugin._get_remap_cache_file()}")
        return 0

    print(f"Effort remapping cache ({len(cache)} entries)")
    print(f"Cache file: {plugin._get_remap_cache_file()}")
    print(f"TTL: {plugin.EFFORT_CACHE_TTL}s (manual entries exempt)")
    print()
    for model in sorted(cache):
        entry = cache[model]
        if not isinstance(entry, dict):
            continue
        mappings = entry.get("mappings") or {}
        manual = bool(entry.get("manual"))
        reasoning_level = entry.get("reasoning_level", "")
        created_at = entry.get("created_at")
        origin = "manual" if manual else "auto"
        age = _fmt_age(created_at)
        print(f"  {model}  [{origin}]")
        print(f"    reasoning_level: {reasoning_level}")
        print(f"    created_at:      {created_at}  ({age})")
        if mappings:
            pairs = ", ".join(f"{k} -> {v}" for k, v in sorted(mappings.items()))
            print(f"    mappings:        {pairs}")
        else:
            print("    mappings:        (none)")
        print()
    return 0


def cmd_reset(plugin) -> int:
    """Clear every effort remapping cache entry and report the count."""
    removed = plugin._clear_remap_cache()
    if removed:
        print(f"Removed {removed} cache entry/entries.")
    else:
        print("Cache already empty; nothing to remove.")
    return 0


def cmd_add(plugin, model: str, from_level: str, to_level: str) -> int:
    """Create a manual override entry (TTL-exempt). Validates effort levels."""
    valid = set(plugin.VALID_EFFORT_LEVELS)
    from_norm = (from_level or "").strip().lower()
    to_norm = (to_level or "").strip().lower()

    errors: List[str] = []
    if not (model or "").strip():
        errors.append("model must not be empty")
    if from_norm not in valid:
        errors.append(f"invalid 'from' effort level '{from_level}' (valid: {', '.join(sorted(valid))})")
    if to_norm not in valid:
        errors.append(f"invalid 'to' effort level '{to_level}' (valid: {', '.join(sorted(valid))})")
    if errors:
        for err in errors:
            print(f"error: {err}", file=sys.stderr)
        return 2

    entry = plugin._record_remap(model, from_norm, to_norm, reasoning_level=from_norm, manual=True)
    norm = plugin._normalize_model_name(model)
    print(f"Added manual override: {norm} {from_norm} -> {to_norm}")
    print(f"  manual: True (TTL-exempt)")
    print(f"  reasoning_level: {entry.get('reasoning_level', from_norm)}")
    print(f"  created_at: {entry.get('created_at')}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="drm",
        description="Inspect and control the dynamic-request-modifier effort remapping cache.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_inspect = sub.add_parser("inspect", help="Show the effort remapping cache with metadata.")
    p_inspect.add_argument("--json", action="store_true", help="Emit raw JSON instead of a formatted view.")

    sub.add_parser("reset", help="Clear all cache entries (auto and manual).")

    p_add = sub.add_parser("add", help="Add a manual effort remapping override (TTL-exempt).")
    p_add.add_argument("model", help="Model name or substring (e.g. qwen4).")
    p_add.add_argument("from_level", help="Source effort level (none/low/medium/high).")
    p_add.add_argument("to_level", help="Target effort level (none/low/medium/high).")

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    plugin = _load_plugin()

    if args.command == "inspect":
        return cmd_inspect(plugin, as_json=getattr(args, "json", False))
    if args.command == "reset":
        return cmd_reset(plugin)
    if args.command == "add":
        return cmd_add(plugin, args.model, args.from_level, args.to_level)
    parser.error(f"unknown command: {args.command}")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())