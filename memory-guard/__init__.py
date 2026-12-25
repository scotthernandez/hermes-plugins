"""Memory Guard Plugin — Reactive MEMORY.md sanitizer, lock-safe compactor, and archiver."""
from __future__ import annotations

import importlib.util
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Dict, Optional

from hermes_constants import get_hermes_home

try:
    from . import compactor as _compactor
except ImportError:
    _comp_spec = importlib.util.spec_from_file_location(
        "memory_guard_compactor", Path(__file__).with_name("compactor.py")
    )
    assert _comp_spec and _comp_spec.loader
    _compactor = importlib.util.module_from_spec(_comp_spec)
    _comp_spec.loader.exec_module(_compactor)

logger = logging.getLogger("hermes.plugin.memory_guard")

_STATE_LOCK = threading.Lock()
_IN_FLIGHT: set[str] = set()
_LAST_RUN: Dict[str, float] = {}
_PLUGIN_CTX: Any = None


def _get_home() -> Path:
    return Path(get_hermes_home())


def _read_env_overrides() -> Dict[str, Optional[str]]:
    return {
        "MEMORY_GUARD_ENABLED": os.environ.get("MEMORY_GUARD_ENABLED"),
        "MEMORY_GUARD_HIGH_WATER_PCT": os.environ.get("MEMORY_GUARD_HIGH_WATER_PCT"),
        "MEMORY_GUARD_TARGET_PCT": os.environ.get("MEMORY_GUARD_TARGET_PCT"),
        "MEMORY_GUARD_COOLDOWN_SECONDS": os.environ.get("MEMORY_GUARD_COOLDOWN_SECONDS"),
        "MEMORY_GUARD_ARCHIVE_MODE": os.environ.get("MEMORY_GUARD_ARCHIVE_MODE"),
        "MEMORY_GUARD_ARCHIVE_DROP_DIR": os.environ.get("MEMORY_GUARD_ARCHIVE_DROP_DIR"),
        "MEMORY_GUARD_FAIL_CLOSED": os.environ.get("MEMORY_GUARD_FAIL_CLOSED"),
        "MEMORY_GUARD_DRY_RUN": os.environ.get("MEMORY_GUARD_DRY_RUN"),
    }


def _load_settings(home: Path) -> Dict[str, Any]:
    return _compactor.load_plugin_settings(home, env_overrides=_read_env_overrides())


def _events_file() -> Path:
    return _get_home() / "logs" / "memory_guard_events.jsonl"


def _profile_name() -> str:
    prof = getattr(_PLUGIN_CTX, "profile_name", None) if _PLUGIN_CTX is not None else None
    return str(prof or "default")


def _make_ctx_llm_fn(ctx: Any):
    def _call(instructions: str, prompt: str) -> Any:
        if ctx is None or getattr(ctx, "llm", None) is None:
            raise RuntimeError("plugin ctx.llm is unavailable")
        resp = ctx.llm.complete_structured(
            instructions=instructions,
            input=[prompt],
            json_mode=True,
            temperature=0.1,
            max_tokens=2400,
            timeout=90,
            purpose="memory-guard-compact",
        )
        if getattr(resp, "parsed", None) is not None:
            return resp.parsed
        return getattr(resp, "text", "")

    return _call


def _run_compact_worker(home: Path, profile: str, settings: Dict[str, Any], force: bool) -> None:
    key = str(home.resolve())
    try:
        res = _compactor.compact_memory_file(
            home,
            _make_ctx_llm_fn(_PLUGIN_CTX),
            profile=profile,
            settings=settings,
            force=force,
        )
        logger.info("memory-guard compact (%s): %s", profile, res.get("status"))
    except Exception as exc:
        logger.warning("memory-guard compact worker error: %s", exc)
        _compactor.append_event(home, {"event": "worker_error", "profile": profile, "error": str(exc)})
    finally:
        with _STATE_LOCK:
            _IN_FLIGHT.discard(key)


def _maybe_schedule_compact(reason: str, *, force: bool = False) -> bool:
    home = _get_home()
    settings = _load_settings(home)
    if not settings.get("enabled", True):
        return False
    key = str(home.resolve())
    now = time.monotonic()
    cooldown = int(settings.get("cooldown_seconds", 300))
    with _STATE_LOCK:
        if key in _IN_FLIGHT:
            return False
        last = _LAST_RUN.get(key)
        if not force and last is not None and (now - last) < cooldown:
            return False
        _IN_FLIGHT.add(key)
        _LAST_RUN[key] = now

    _compactor.append_event(home, {"event": "compact_scheduled", "profile": _profile_name(), "reason": reason})
    t = threading.Thread(
        target=_run_compact_worker,
        args=(home, _profile_name(), settings, force),
        name="memory-guard-compact",
        daemon=True,
    )
    t.start()
    return True


def _needs_compaction_quick(home: Path, settings: Dict[str, Any], *, check_corrupt: bool = False) -> bool:
    target = home / "memories" / "MEMORY.md"
    if not target.is_file():
        return False
    limit = _compactor.resolve_memory_char_limit(home)
    high_water = int(limit * int(settings.get("high_water_pct", 85)) / 100)
    try:
        size = os.path.getsize(target)
    except OSError:
        return False
    if size >= high_water:
        return True
    if check_corrupt:
        try:
            text = target.read_text(encoding="utf-8", errors="replace")
            return bool(_compactor.CORRUPT_TOKEN_RE.search(text) or _compactor.MANGLED_SEP_RE.search(text))
        except OSError:
            return False
    return False


def _on_pre_tool_call(tool_name: str, args: Any = None, **kwargs: Any) -> Optional[Dict[str, Any]]:
    try:
        if tool_name != "memory" or not isinstance(args, dict):
            return None
        home = _get_home()
        settings = _load_settings(home)
        if not settings.get("strip_corrupt_tokens", True):
            return None
        updates = _compactor.sanitize_memory_tool_args(args)
        if not updates:
            return None
        _compactor.append_event(
            home,
            {
                "event": "delimiter_stripped",
                "profile": _profile_name(),
                "session_id": str(kwargs.get("session_id") or ""),
                "fields": sorted(updates.keys()),
            },
        )
        return {"action": "modify", "args": updates}
    except Exception as exc:
        logger.warning("memory-guard pre_tool_call error (allowing call): %s", exc)
        return None


def _on_post_tool_call(tool_name: str, result: Any = None, **kwargs: Any) -> None:
    try:
        if tool_name != "memory":
            return
        result_str = str(result or "")
        if "would put memory at" in result_str or "char limit" in result_str.lower():
            _maybe_schedule_compact("cap_exceeded", force=True)
            return
        home = _get_home()
        settings = _load_settings(home)
        if _needs_compaction_quick(home, settings, check_corrupt=False):
            _maybe_schedule_compact("high_water")
    except Exception as exc:
        logger.warning("memory-guard post_tool_call error: %s", exc)


def _on_session_end(**kwargs: Any) -> None:
    try:
        home = _get_home()
        settings = _load_settings(home)
        if _needs_compaction_quick(home, settings, check_corrupt=True):
            _maybe_schedule_compact("session_end")
    except Exception as exc:
        logger.warning("memory-guard session_end error: %s", exc)


def _handle_memory_guard_command(raw_args: str = "") -> str:
    cmd = (raw_args or "").strip().lower()
    home = _get_home()
    settings = _load_settings(home)
    if cmd in ("dry-run", "dryrun"):
        res = _compactor.compact_memory_file(
            home, _make_ctx_llm_fn(_PLUGIN_CTX), profile=_profile_name(), settings=settings, force=True, dry_run=True
        )
        return json.dumps(res, indent=2)
    if cmd == "compact":
        res = _compactor.compact_memory_file(
            home, _make_ctx_llm_fn(_PLUGIN_CTX), profile=_profile_name(), settings=settings, force=True, dry_run=False
        )
        return json.dumps(res, indent=2)

    target = home / "memories" / "MEMORY.md"
    limit = _compactor.resolve_memory_char_limit(home)
    chars = len(target.read_text(encoding="utf-8", errors="replace")) if target.is_file() else 0
    pct = (chars / limit * 100.0) if limit else 0.0
    lines = [
        f"**memory-guard** (`{_profile_name()}`)",
        f"- `MEMORY.md`: {chars}/{limit} chars ({pct:.1f}%)",
        f"- Settings: enabled={settings['enabled']}, high_water={settings['high_water_pct']}%, "
        f"target={settings['target_pct']}%, cooldown={settings['cooldown_seconds']}s, "
        f"archive_mode={settings['archive_mode']}, fail_closed={settings['fail_closed']}",
    ]
    log_path = _events_file()
    if log_path.is_file():
        recent = [ln for ln in log_path.read_text(encoding="utf-8", errors="replace").splitlines() if ln.strip()][-5:]
        if recent:
            lines.append("\n**Recent Events:**")
            for ln in recent:
                try:
                    ev = json.loads(ln)
                    lines.append(f"- `{ev.get('timestamp', '')}` `{ev.get('event', '')}` {ev.get('status', ev.get('reason', ''))}")
                except json.JSONDecodeError:
                    continue
    else:
        lines.append(f"- Events: none yet (`{log_path}`)")
    return "\n".join(lines)


def register(ctx: Any) -> None:
    global _PLUGIN_CTX
    _PLUGIN_CTX = ctx
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_hook("post_tool_call", _on_post_tool_call)
    ctx.register_hook("on_session_end", _on_session_end)
    ctx.register_command(
        "memory-guard",
        handler=_handle_memory_guard_command,
        description="Inspect MEMORY.md guard status, run dry-run, or compact now.",
    )
