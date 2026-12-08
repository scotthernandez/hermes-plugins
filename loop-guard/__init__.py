"""Loop Guard Plugin — Zero-I/O per-session detection and blocking of identical repeated tool calls."""

from __future__ import annotations

import hashlib
import json
import logging
from collections import OrderedDict, deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger("hermes.plugin.loop_guard")

_MAX_SESSIONS = 200
_WINDOW_SIZE = 30
_CONSECUTIVE_LIMIT = 2  # allow up to 2 consecutive identical calls; block on 3rd+
_WINDOW_LIMIT = 3       # allow up to 3 identical calls in recent window; block on 4th+

# session_id -> deque of recent (tool_name, args_hash)
_SESSION_HISTORY: "OrderedDict[str, Deque[tuple[str, str]]]" = OrderedDict()


def _events_file() -> Path:
    return Path(get_hermes_home()) / "logs" / "loop_guard_events.jsonl"


def _record_event(tool_name: str, session_id: str, reason: str, count: int) -> None:
    try:
        path = _events_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": "loop_blocked",
            "tool": tool_name,
            "session_id": session_id,
            "reason": reason,
            "count": count,
        }
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except Exception:
        pass


def _fingerprint_call(tool_name: str, args: Any) -> str:
    try:
        payload = json.dumps(args if args is not None else {}, sort_keys=True, default=str)
    except Exception:
        payload = str(args)
    return hashlib.sha256(f"{tool_name}\0{payload}".encode("utf-8", errors="replace")).hexdigest()[:16]


def _on_pre_tool_call(tool_name: str, args: Any = None, **kwargs: Any) -> Optional[Dict[str, Any]]:
    try:
        sid = str(kwargs.get("session_id") or "default")
        fp = _fingerprint_call(tool_name, args)

        hist = _SESSION_HISTORY.get(sid)
        if hist is None:
            hist = deque(maxlen=_WINDOW_SIZE)
            _SESSION_HISTORY[sid] = hist
            while len(_SESSION_HISTORY) > _MAX_SESSIONS:
                _SESSION_HISTORY.popitem(last=False)
        else:
            _SESSION_HISTORY.move_to_end(sid)

        consec = 0
        for prev_tool, prev_fp in reversed(hist):
            if prev_tool == tool_name and prev_fp == fp:
                consec += 1
            else:
                break

        total_in_window = sum(1 for t, f in hist if t == tool_name and f == fp)

        if consec >= _CONSECUTIVE_LIMIT:
            _record_event(tool_name, sid, "consecutive_repeat", consec + 1)
            return {
                "action": "block",
                "message": (
                    f"Loop-guard: blocked identical consecutive `{tool_name}` call "
                    f"(attempt #{consec + 1}). Use the prior output or change your approach."
                ),
            }

        if total_in_window >= _WINDOW_LIMIT:
            _record_event(tool_name, sid, "window_repeat", total_in_window + 1)
            return {
                "action": "block",
                "message": (
                    f"Loop-guard: `{tool_name}` with identical arguments was already called "
                    f"{total_in_window} times recently. Use the prior output or change your approach."
                ),
            }

        hist.append((tool_name, fp))
        return None
    except Exception as exc:
        logger.warning("loop-guard error (allowing call): %s", exc)
        return None


def _handle_loop_guard_command(raw_args: str = "") -> str:
    log_path = _events_file()
    if not log_path.exists():
        return f"loop-guard is active. No loops blocked yet ({log_path})."
    counts: Dict[str, int] = {}
    recent = []
    with log_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
                tool = str(entry.get("tool") or "unknown")
                counts[tool] = counts.get(tool, 0) + 1
                recent.append(entry)
            except Exception:
                continue
    out = [f"**Loop Guard Summary** (`{log_path}`, total blocked: {sum(counts.values())})"]
    for k, v in sorted(counts.items(), key=lambda x: -x[1]):
        out.append(f"- `{k}`: {v}")
    if recent:
        out.append("\n**Recent Blocks:**")
        for r in recent[-5:]:
            out.append(f"- `{r.get('timestamp', '')}` `{r.get('tool')}` ({r.get('reason')}, #{r.get('count')})")
    return "\n".join(out)


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", _on_pre_tool_call)
    ctx.register_command(
        "loop-guard",
        handler=_handle_loop_guard_command,
        description="Inspect loop-guard blocked repeat metrics.",
    )
