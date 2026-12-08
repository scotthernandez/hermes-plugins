"""Dynamic Request Modifier Plugin — Dynamically modifies outbound LLM request parameters via an auxiliary classifier."""

from __future__ import annotations

from collections import OrderedDict
import json
import logging
import os
import re
import threading
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from hermes_constants import get_hermes_home

logger = logging.getLogger("hermes.plugin.dynamic_request_modifier")

MODIFIER_ENDPOINT = os.environ.get("DYNAMIC_REQUEST_MODIFIER_ENDPOINT", "").strip()
MODIFIER_MODEL = os.environ.get("DYNAMIC_REQUEST_MODIFIER_MODEL", "").strip()
CLEAN_FOLLOWUP_MODE = os.environ.get("DYNAMIC_REQUEST_MODIFIER_CLEAN_FOLLOWUP", "step_down").strip().lower()
THINKING_WITH_TOOLS = os.environ.get("DYNAMIC_REQUEST_MODIFIER_THINKING_WITH_TOOLS", "auto").strip().lower()
DEFAULT_SKIP_MODELS = "hermes-routing,hermes-fast,hermes-ops,hermes-compact,hermes-vision-low"
SKIP_MODELS: set[str] = {
    m.strip().lower()
    for m in os.environ.get("DYNAMIC_REQUEST_MODIFIER_SKIP_MODELS", DEFAULT_SKIP_MODELS).split(",")
    if m.strip()
}
# Model-specific effort remapping: pattern:from_level=to_level (comma-separated)
# Example: "qwen4:medium=low,hermes-vision:medium=low"
EFFORT_REMAP_RAW = os.environ.get("DYNAMIC_REQUEST_MODIFIER_EFFORT_REMAP", "").strip()
EFFORT_REMAP: list[tuple[str, str, str]] = []
for _entry in EFFORT_REMAP_RAW.split(","):
    _entry = _entry.strip()
    if not _entry or ":" not in _entry or "=" not in _entry:
        continue
    _pattern, _levels = _entry.split(":", 1)
    _from, _to = _levels.split("=", 1)
    _pattern = _pattern.strip().lower()
    _from = _from.strip().lower()
    _to = _to.strip().lower()
    if _pattern and _from and _to:
        EFFORT_REMAP.append((_pattern, _from, _to))

# DRM-12/DRM-13: persistent effort remapping cache with TTL expiration and manual overrides.
# Entries are stored as JSON at $HERMES_HOME/cache/effort_remap.json (or EFFORT_CACHE_PATH).
# Auto-detected entries expire after EFFORT_CACHE_TTL seconds; manual entries (added via
# `hermes drm add`) are exempt from TTL until `hermes drm reset` clears them.
EFFORT_CACHE_TTL_RAW = os.environ.get("DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_TTL", "3600").strip()
try:
    EFFORT_CACHE_TTL = int(EFFORT_CACHE_TTL_RAW)
except ValueError:
    EFFORT_CACHE_TTL = 3600
EFFORT_CACHE_PATH_RAW = os.environ.get("DYNAMIC_REQUEST_MODIFIER_EFFORT_CACHE_PATH", "").strip()
VALID_EFFORT_LEVELS = ("none", "low", "medium", "high", "xhigh")

AUX_TASK = "dynamic_request_modifier"
PLUGIN_DIR = Path(__file__).parent
FEW_SHOT_FILE = PLUGIN_DIR / "triage_few_shot.json"

# DRM-18: Pluggable Turn-1 classifier modes (design §4.3/§4.4).
# classifier_mode ("heuristic" | "embedding" | "llm") and default_turn1_effort are
# read from plugins.entries.dynamic-request-modifier.settings (profile config.yaml),
# falling back to env vars, then to the legacy defaults ("llm" / "medium").
# An unknown classifier_mode degrades to "llm" with a warning (never blocks the turn).
VALID_CLASSIFIER_MODES = ("heuristic", "embedding", "llm")
DEFAULT_CLASSIFIER_MODE = "llm"
DEFAULT_TURN1_EFFORT_FALLBACK = "medium"
EMBEDDING_ENDPOINT = os.environ.get(
    "DYNAMIC_REQUEST_MODIFIER_EMBEDDING_ENDPOINT",
    "http://192.168.1.105:1236/embeddings",
).strip()
EMBEDDING_MODEL = os.environ.get("DYNAMIC_REQUEST_MODIFIER_EMBEDDING_MODEL", "nomic-embed-text-v1.5").strip()
EMBEDDING_TIMEOUT_S = 0.5
CENTROIDS_FILE = PLUGIN_DIR / "triage_centroids.json"

MAX_CLASSIFIER_PROMPT_CHARS = 800
_CLASSIFIER_HEAD_CHARS = 600
_CLASSIFIER_TAIL_CHARS = 200

_PLUGIN_CTX: Any = None
_STATE_LOCK = threading.Lock()
_TURN_EFFORT_CACHE: OrderedDict[tuple[str, str], str] = OrderedDict()
# DRM-11: model identity tracking. _TURN_EFFORT_MODEL records which model produced each
# cached effort entry so entries can be purged when the provider switches models;
# _LAST_RESPONSE_MODEL holds the model observed in the most recent LLM response.
_TURN_EFFORT_MODEL: Dict[tuple[str, str], str] = {}
_LAST_RESPONSE_MODEL: str = ""
_MAX_TURN_CACHE = 256
_PROFILE_CONFIG_CACHE: Dict[str, tuple[int, tuple[str, Dict[str, Any]]]] = {}
_CRON_CHANNEL_RE = re.compile(r"(^|[-_:])cron([-_:]|$)", re.IGNORECASE)


def _get_audit_log_file() -> Path:
    return Path(get_hermes_home()) / "logs" / "dynamic_request_modifier_audit.jsonl"


def _resolve_channel_name(context: Optional[Dict[str, Any]]) -> str:
    """Resolve the active channel name for settings override lookup.

    ``platform == "cron"`` or a cron session/task id pattern (``cron``,
    ``cron_<id>``, ``task-cron-...``) resolves to the ``cron`` channel;
    otherwise the platform name itself is the channel key.
    """
    ctx = context or {}
    platform = str(ctx.get("platform") or "").strip().lower()
    if platform == "cron":
        return "cron"
    for key in ("session_id", "task_id"):
        val = str(ctx.get(key) or "")
        if val and _CRON_CHANNEL_RE.search(val):
            return "cron"
    return platform


def _deep_merge_settings(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    """Recursively merge ``override`` over a copy of ``base`` (override wins)."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_settings(merged[key], value)
        else:
            merged[key] = value
    return merged


def _parse_profile_config(cfg_path: Path) -> tuple[str, Dict[str, Any]]:
    """Parse ``(pinned_reasoning_effort, base_settings)`` from config.yaml. No locking."""
    pinned, base_settings = "", {}
    try:
        text = cfg_path.read_text(encoding="utf-8")
        try:
            import yaml  # type: ignore

            cfg = yaml.safe_load(text) or {}
            if isinstance(cfg, dict):
                val = (cfg.get("agent") or {}).get("reasoning_effort")
                if val is False:
                    # YAML 1.1 parses unquoted `off`/`no`/`false` as boolean False;
                    # normalize to the "off" pinned level (DRM-16 Qwen4 disable path).
                    pinned = "off"
                elif val not in (None, "", "auto"):
                    pinned = str(val).strip().lower()
                entry = ((cfg.get("plugins") or {}).get("entries") or {}).get("dynamic-request-modifier") or {}
                settings = entry.get("settings")
                if isinstance(settings, dict):
                    base_settings = settings
        except Exception:
            in_agent = False
            for line in text.splitlines():
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                if not line[0].isspace():
                    in_agent = line.strip().startswith("agent:")
                    continue
                if in_agent:
                    m = re.match(r"^\s+reasoning_effort:\s*(.*?)\s*$", line)
                    if m:
                        raw = m.group(1).strip().strip("'\"").lower()
                        if raw not in ("", "none", "~", "null", "auto") or m.group(1).strip().strip("'\"") == "none":
                            pinned = raw
                        if m.group(1).strip().strip("'\"").lower() == "none":
                            pinned = "none"
                        break
    except Exception as exc:
        logger.debug("Failed to read profile config %s: %s", cfg_path, exc)
    return pinned, base_settings


def _load_profile_config(context: Optional[Dict[str, Any]] = None) -> tuple[str, Dict[str, Any]]:
    """Return ``(pinned_reasoning_effort, plugin_settings)`` from the active profile's config.yaml.

    ``plugin_settings`` is ``plugins.entries.dynamic-request-modifier.settings``
    with ``channels.<name>`` overrides deep-merged over the base settings
    (channel wins; the resolved channel key is stripped from the result).
    Missing/absent settings degrade to an empty dict; never raises. Cached by
    file mtime_ns so config changes are picked up on the next LLM call without
    a gateway reload.
    """
    cfg_path = Path(get_hermes_home()) / "config.yaml"
    try:
        mtime_ns = cfg_path.stat().st_mtime_ns
    except OSError:
        return "", {}
    key = str(cfg_path)
    with _STATE_LOCK:
        cached = _PROFILE_CONFIG_CACHE.get(key)
    if cached is not None and cached[0] == mtime_ns:
        pinned, base_settings = cached[1]
    else:
        pinned, base_settings = _parse_profile_config(cfg_path)
        with _STATE_LOCK:
            _PROFILE_CONFIG_CACHE[key] = (mtime_ns, (pinned, base_settings))
    channel = _resolve_channel_name(context)
    channels = base_settings.get("channels")
    if channel and isinstance(channels, dict):
        override = channels.get(channel)
        if isinstance(override, dict):
            merged = _deep_merge_settings(base_settings, override)
            merged.pop("channels", None)
            return pinned, merged
    return pinned, {k: v for k, v in base_settings.items() if k != "channels"}

FAST_NONE_PROMPTS = {
    "hi", "hello", "hey", "yes", "no", "ok", "okay", "thanks", "thank you",
    "status", "ping", "whoami", "clear", "exit", "quit", "help"
}

EFFORT_BUDGETS: Dict[str, int] = {
    "none": 0,
    "low": 384,
    "medium": 1024,
    "high": 2048,
}

# DRM-16: pinned-profile thinking budgets. Design §4.2 lists 384/1024/2048 for
# minimal/low/medium/high; minimal maps to the low budget (384).
_PINNED_THINKING_BUDGETS: Dict[str, int] = {
    "minimal": 384,
    "low": 384,
    "medium": 1024,
    "high": 2048,
}

_LOCAL_EXTRA_BODY_PROVIDERS = {"local", "custom", "openai_compat", "llama_cpp", ""}
# Local models whose wire reasoning_effort should normalize "auto"/"medium" to "high"
# (Qwen4-35B-A3B wire-level compatibility: never emit "medium" to Qwen4).
_HIGH_REASONING_LOCAL_MODELS = {"hermes-brain", "hermes-code", "hermes-research", "hermes-reasoner"}
_TOOL_ERROR_RE = re.compile(
    r"(?:traceback \(most recent call last\)|syntaxerror:|\"success\"\s*:\s*false|\"error\"\s*:(?!\s*(?:null\b|false\b|\"\"\s*[,}]))|\"exit_code\"\s*:\s*-?[1-9]\d*|command exited with code -?[1-9]|returned non-zero exit status)",
    re.IGNORECASE,
)
_MEMORY_CONTEXT_RE = re.compile(r"<\s*memory-context\s*>[\s\S]*?</\s*memory-context\s*>", re.IGNORECASE)
_MEMORY_FENCE_TAG_RE = re.compile(r"</?\s*memory-context\s*>", re.IGNORECASE)
_SYSTEM_REMINDER_RE = re.compile(r"<\s*system-reminder\s*>[\s\S]*?</\s*system-reminder\s*>", re.IGNORECASE)
_RECALL_SYSTEM_NOTE_RE = re.compile(
    r"\[System note:\s*The following is recalled memory context,[^\]]*\]\s*",
    re.IGNORECASE,
)
_LEADING_TIMESTAMP_RE = re.compile(
    r"^\[(?:[A-Z][a-z]{2}\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\s+[A-Za-z0-9_+\-/:]+)?|\d{4}-\d{2}-\d{2}T[^\]]+)\]\s*"
)
_BG_REVIEW_PROMPT_PREFIX = "Review the conversation above and "
_EFFORT_WORD_RE = re.compile(r"\b(NONE|LOW|MEDIUM|HIGH)\b")


def _strip_injected_prompt_wrappers(text: str) -> str:
    """Strip Hermes memory/system wrappers and leading gateway timestamps from user text."""
    cleaned = _MEMORY_CONTEXT_RE.sub("", text or "")
    cleaned = _SYSTEM_REMINDER_RE.sub("", cleaned)
    cleaned = _RECALL_SYSTEM_NOTE_RE.sub("", cleaned)
    cleaned = _MEMORY_FENCE_TAG_RE.sub("", cleaned).lstrip()
    while cleaned:
        stripped = _LEADING_TIMESTAMP_RE.sub("", cleaned, count=1)
        if stripped == cleaned:
            break
        cleaned = stripped.lstrip()
    return cleaned.strip()


def _truncate_for_classifier(prompt: str, max_chars: int = MAX_CLASSIFIER_PROMPT_CHARS) -> str:
    """Bound prompt length sent to the classifier while keeping head intent and trailing ask."""
    if len(prompt) <= max_chars:
        return prompt
    head_chars = _CLASSIFIER_HEAD_CHARS if max_chars == MAX_CLASSIFIER_PROMPT_CHARS else max(1, (max_chars * 3) // 4)
    tail_chars = _CLASSIFIER_TAIL_CHARS if max_chars == MAX_CLASSIFIER_PROMPT_CHARS else max(1, max_chars - head_chars)
    return f"{prompt[:head_chars].rstrip()}\n...\n{prompt[-tail_chars:].lstrip()}"


def _normalize_model_name(model: str) -> str:
    m = (model or "").strip().lower()
    return m.rsplit("/", 1)[-1] if "/" in m else m


def _should_skip_model(target_model: str) -> bool:
    """Return True when target_model is a non-reasoning model or matches MODIFIER_MODEL."""
    raw = (target_model or "").strip().lower()
    if not raw:
        return False
    norm = _normalize_model_name(raw)
    if raw in SKIP_MODELS or norm in SKIP_MODELS:
        return True
    mod_raw = MODIFIER_MODEL.strip().lower()
    if mod_raw and (raw == mod_raw or norm == _normalize_model_name(mod_raw)):
        return True
    return False


def _remap_effort_for_model(model: str, effort: str) -> str:
    """Apply model-specific effort remapping if configured (e.g., qwen4:medium=low)."""
    if not model or not EFFORT_REMAP:
        return effort
    raw = model.strip().lower()
    norm = _normalize_model_name(raw)
    for pattern, from_level, to_level in EFFORT_REMAP:
        if effort == from_level and (pattern in raw or pattern in norm):
            return to_level
    return effort


# ---------------------------------------------------------------------------
# Persistent effort remapping cache (DRM-12 TTL expiration, DRM-13 CLI control)
# ---------------------------------------------------------------------------
# The cache maps a normalized model name to an entry:
#   {
#     "mappings": {from_effort: to_effort, ...},
#     "manual": bool,            # True when added via `hermes drm add` (TTL-exempt)
#     "reasoning_level": str,    # original effort level that triggered the remap
#     "created_at": float        # unix timestamp (seconds)
#   }
# Auto-detected entries (manual=False) expire after EFFORT_CACHE_TTL seconds on load;
# manual entries persist until `hermes drm reset`.


def _get_remap_cache_file() -> Path:
    """Return the path to the persistent effort remapping cache JSON (DRM-12/DRM-13)."""
    if EFFORT_CACHE_PATH_RAW:
        return Path(EFFORT_CACHE_PATH_RAW)
    return Path(get_hermes_home()) / "cache" / "effort_remap.json"


def _load_remap_cache() -> Dict[str, Any]:
    """Load the effort remapping cache, expiring stale auto entries (DRM-12).

    Returns the cache dict keyed by normalized model name. Non-manual entries older
    than ``EFFORT_CACHE_TTL`` seconds are dropped and an audit event is logged. Manual
    entries are never expired by TTL. A missing or corrupt file yields an empty cache.
    """
    cache_file = _get_remap_cache_file()
    if not cache_file.exists():
        return {}
    try:
        with open(cache_file, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except (OSError, json.JSONDecodeError) as exc:
        logger.debug("Failed to read effort remapping cache %s: %s", cache_file, exc)
        return {}
    if not isinstance(raw, dict):
        return {}

    now = time.time()
    expired: List[str] = []
    cleaned: Dict[str, Any] = {}
    for model, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("manual"):
            cleaned[model] = entry
            continue
        created_at = entry.get("created_at")
        if not isinstance(created_at, (int, float)):
            # Missing/invalid timestamp: treat as auto entry and expire it.
            expired.append(model)
            continue
        if (now - created_at) > EFFORT_CACHE_TTL:
            expired.append(model)
            continue
        cleaned[model] = entry

    if expired:
        _log_audit_event("effort_remap_ttl_expiry", expired=sorted(expired), count=len(expired))
        logger.info(
            "dynamic_request_modifier: expired %d effort remapping cache entries (TTL %ds)",
            len(expired),
            EFFORT_CACHE_TTL,
        )
        # Persist the cleaned cache so expired entries do not reappear on next load.
        _save_remap_cache(cleaned)
    return cleaned


def _save_remap_cache(cache: Dict[str, Any]) -> None:
    """Atomically write the effort remapping cache to disk (DRM-12/DRM-13)."""
    cache_file = _get_remap_cache_file()
    try:
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = cache_file.with_suffix(".json.tmp")
        with open(tmp_file, "w", encoding="utf-8") as f:
            json.dump(cache, f, indent=2, sort_keys=True)
        tmp_file.replace(cache_file)
    except OSError as exc:
        logger.debug("Failed to write effort remapping cache %s: %s", cache_file, exc)


def _record_remap(
    model: str,
    from_level: str,
    to_level: str,
    reasoning_level: str = "",
    manual: bool = False,
) -> Dict[str, Any]:
    """Record (or update) an effort remapping entry in the persistent cache (DRM-12/DRM-13).

    ``model`` is normalized via :func:`_normalize_model_name`. Manual entries are marked
    ``manual=True`` and are exempt from TTL expiration. Returns the updated entry.
    """
    norm = _normalize_model_name(model)
    from_level = (from_level or "").strip().lower()
    to_level = (to_level or "").strip().lower()
    reasoning_level = (reasoning_level or from_level).strip().lower()
    with _STATE_LOCK:
        cache = _load_remap_cache()
        entry = cache.get(norm)
        if not isinstance(entry, dict):
            entry = {"mappings": {}, "manual": False, "reasoning_level": reasoning_level, "created_at": time.time()}
        mappings = entry.get("mappings")
        if not isinstance(mappings, dict):
            mappings = {}
        mappings[from_level] = to_level
        entry["mappings"] = mappings
        # A manual override always wins; auto detection never downgrades a manual entry.
        if manual:
            entry["manual"] = True
        entry["reasoning_level"] = reasoning_level
        entry["created_at"] = time.time()
        cache[norm] = entry
        _save_remap_cache(cache)
        return entry


def _clear_remap_cache() -> int:
    """Remove every effort remapping cache entry (auto and manual); return the count (DRM-13)."""
    with _STATE_LOCK:
        cache = _load_remap_cache()
        count = len(cache)
        if count:
            _save_remap_cache({})
            _log_audit_event("effort_remap_reset", removed=count)
        return count


def _remap_local_wire_effort(model: str, level: str) -> Optional[str]:
    """Normalize a local wire reasoning_effort level for Qwen4-35B-A3B compatibility.

    Returns the wire-safe level, or None when the level must be dropped entirely
    ("none"/"off", or a cache/env remap targeting "none"/"off"). Persisted cache and
    EFFORT_REMAP env rules take precedence; otherwise "minimal" maps to "low" and
    "auto"/"medium" map to "high" for _HIGH_REASONING_LOCAL_MODELS else "low".
    """
    s = (level or "").strip().lower()
    if not s or s in ("none", "off"):
        return None
    remapped = _apply_remap_cache(model, s)
    if remapped == s:
        remapped = _remap_effort_for_model(model, s)
    if remapped != s:
        return None if remapped in ("none", "off") else remapped
    if s == "minimal":
        return "low"
    if s in ("auto", "medium"):
        return "high" if _normalize_model_name(model) in _HIGH_REASONING_LOCAL_MODELS else "low"
    return s


def _sanitize_local_wire_effort(request: Dict[str, Any], provider: str = "", model: str = "") -> Optional[Dict[str, Any]]:
    """Sanitize wire reasoning_effort and nested reasoning dicts on local providers (DRM-14).

    Strips nested ``reasoning`` dicts, drops reasoning_effort entirely when thinking is
    explicitly disabled (``enable_thinking: false``), and remaps unsupported wire levels
    via :func:`_remap_local_wire_effort`. Returns ``{"request": request}`` when the
    request was modified, otherwise None (no-op). Non-local providers are never touched.
    """
    if (provider or "").lower() not in _LOCAL_EXTRA_BODY_PROVIDERS:
        return None
    changed = False
    norm_model = _normalize_model_name(model or str(request.get("model") or ""))
    if isinstance(request.get("reasoning"), dict):
        request.pop("reasoning", None)
        changed = True
    extra_body = request.get("extra_body")
    if isinstance(extra_body, dict):
        if isinstance(extra_body.get("reasoning"), dict):
            extra_body.pop("reasoning", None)
            changed = True
        ctk = extra_body.get("chat_template_kwargs")
        if isinstance(ctk, dict) and ctk.get("enable_thinking") is False:
            if request.pop("reasoning_effort", None) is not None:
                changed = True
            if extra_body.pop("reasoning_effort", None) is not None:
                changed = True
            return {"request": request} if changed else None
    if "reasoning_effort" in request:
        raw_eff = str(request.get("reasoning_effort") or "").strip().lower()
        mapped = _remap_local_wire_effort(norm_model, raw_eff)
        if mapped is None:
            request.pop("reasoning_effort", None)
            changed = True
        elif mapped != raw_eff:
            request["reasoning_effort"] = mapped
            changed = True
    if isinstance(extra_body, dict) and "reasoning_effort" in extra_body:
        raw_eb = str(extra_body.get("reasoning_effort") or "").strip().lower()
        mapped_eb = _remap_local_wire_effort(norm_model, raw_eb)
        if mapped_eb is None:
            extra_body.pop("reasoning_effort", None)
            changed = True
        elif mapped_eb != raw_eb:
            extra_body["reasoning_effort"] = mapped_eb
            changed = True
    return {"request": request} if changed else None


def _apply_remap_cache(model: str, effort: str) -> str:
    """Apply a persisted effort remapping for ``model`` if one is cached (DRM-12/DRM-13).

    Manual overrides take precedence over auto-detected entries. Returns the (possibly
    remapped) effort level. Never raises: a missing cache or entry is a no-op.
    """
    if not model or not effort:
        return effort
    norm = _normalize_model_name(model)
    if not norm:
        return effort
    cache = _load_remap_cache()
    entry = cache.get(norm)
    if not isinstance(entry, dict):
        return effort
    mappings = entry.get("mappings")
    if not isinstance(mappings, dict):
        return effort
    remapped = mappings.get(effort)
    if isinstance(remapped, str) and remapped:
        return remapped
    return effort


def _invalidate_model_cache(old_model: str) -> int:
    """Purge every turn-effort cache entry recorded under ``old_model`` (DRM-11).

    Effort remapping is model-specific, so entries cached while ``old_model`` served
    the request are stale once the provider switches models. Returns the number of
    purged entries.
    """
    old_norm = _normalize_model_name(old_model)
    if not old_norm:
        return 0
    purged_keys: List[tuple[str, str]] = []
    with _STATE_LOCK:
        for key, model in list(_TURN_EFFORT_MODEL.items()):
            if _normalize_model_name(model) == old_norm:
                purged_keys.append(key)
        for key in purged_keys:
            _TURN_EFFORT_CACHE.pop(key, None)
            _TURN_EFFORT_MODEL.pop(key, None)
    return len(purged_keys)


def _check_model_identity_change(new_model: str) -> None:
    """Compare the response model against the last observed one; invalidate on change (DRM-11)."""
    global _LAST_RESPONSE_MODEL
    new_model = (new_model or "").strip()
    if not new_model:
        return
    with _STATE_LOCK:
        old_model = _LAST_RESPONSE_MODEL
    if old_model and _normalize_model_name(old_model) != _normalize_model_name(new_model):
        purged = _invalidate_model_cache(old_model)
        message = f"[DRM] Invalidation: {old_model} → {new_model}"
        _log_audit_event(
            "model_identity_change",
            old_model=old_model,
            new_model=new_model,
            purged=purged,
            message=message,
        )
        logger.info(
            "dynamic_request_modifier: model identity change %s -> %s, purged %d cache entries",
            old_model,
            new_model,
            purged,
        )
    with _STATE_LOCK:
        _LAST_RESPONSE_MODEL = new_model


def _on_llm_response(request: Dict[str, Any], next_call: Any, **context: Any) -> Any:
    """llm_execution middleware: observe the provider response and detect model identity changes (DRM-11).

    When the provider serves the request from a different model than the one that
    produced the cached effort remapping (e.g. a fallback/redirect switch such as
    Qwen4 -> Swift), the cached entries for the old model are stale and are purged.
    The response itself is never modified.
    """
    response = next_call()
    try:
        new_model = ""
        if isinstance(response, dict):
            new_model = str(response.get("model") or "")
        elif response is not None:
            new_model = str(getattr(response, "model", "") or "")
        if new_model:
            _check_model_identity_change(new_model)
    except Exception as exc:
        logger.debug("dynamic_request_modifier: model identity check failed: %s", exc)
    return response


def _is_background_review(clean_prompt: str) -> bool:
    return threading.current_thread().name.startswith("bg-review") or clean_prompt.startswith(_BG_REVIEW_PROMPT_PREFIX)


def _thinking_with_tools_flag() -> Optional[bool]:
    """Map THINKING_WITH_TOOLS to chat_template_kwargs.auto_disable_thinking_with_tools, or None to omit."""
    val = THINKING_WITH_TOOLS.strip().lower()
    if val in ("true", "1", "yes"):
        return False
    if val in ("false", "0", "no"):
        return True
    return None


def _load_few_shot_examples() -> str:
    if not FEW_SHOT_FILE.exists():
        return ""
    try:
        with open(FEW_SHOT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            lines = [f"Input: {item['prompt']}\nClassification: {item['effort']}" for item in data[:12]]
            return "\n\n".join(lines)
    except Exception as exc:
        logger.debug("Failed to load few-shot examples: %s", exc)
        return ""


def _parse_effort(raw_text: str) -> str:
    match = _EFFORT_WORD_RE.search((raw_text or "").strip().upper())
    return match.group(1).lower() if match else "medium"


def _classify_effort(prompt: str) -> tuple[str, float]:
    few_shot = _load_few_shot_examples()
    bounded_prompt = _truncate_for_classifier(prompt)
    system_msg = (
        "You are a strict, ultra-fast intent classifier. Do NOT answer the user's input. "
        "Classify the user prompt's required reasoning effort into exactly ONE uppercase word: "
        "NONE (greetings, acknowledgments, simple yes/no, trivial facts), "
        "LOW (quick commands, git status, file cat, single status/sensor/tool check), "
        "MEDIUM (standard coding, single-file edits, writing functions, explanations, general tasks), or "
        "HIGH (multi-step planning, systems architecture, debugging traces, deep research). "
        "Reply with ONLY one word: NONE, LOW, MEDIUM, or HIGH."
    )
    user_content = (
        f"{few_shot}\n\nInput: {bounded_prompt}\nClassification:"
        if few_shot
        else f"Input: {bounded_prompt}\nClassification:"
    )
    messages = [
        {"role": "system", "content": system_msg},
        {"role": "user", "content": user_content},
    ]

    if not MODIFIER_ENDPOINT:
        if _PLUGIN_CTX is None or not hasattr(_PLUGIN_CTX, "llm"):
            raise RuntimeError("PluginContext.llm unavailable and DYNAMIC_REQUEST_MODIFIER_ENDPOINT is unset")
        t0 = time.time()
        res = _PLUGIN_CTX.llm.complete(
            messages,
            temperature=0.0,
            max_tokens=5,
            timeout=1.8,
            purpose="request_effort_classification",
            task=AUX_TASK,
        )
        dt = (time.time() - t0) * 1000.0
        return _parse_effort(res.text), dt

    payload: Dict[str, Any] = {
        "messages": messages,
        "max_tokens": 5,
        "chat_template_kwargs": {"enable_thinking": False},
        "temperature": 0.0,
    }
    if MODIFIER_MODEL:
        payload["model"] = MODIFIER_MODEL

    req = urllib.request.Request(
        MODIFIER_ENDPOINT,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )

    t0 = time.time()
    with urllib.request.urlopen(req, timeout=1.8) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        dt = (time.time() - t0) * 1000.0
        return _parse_effort(res["choices"][0]["message"]["content"]), dt


# DRM-18: Heuristic classifier (0ms) — regex tier for short read/status/git commands.
_SHORT_COMMAND_RE = re.compile(
    r"^(?:read|cat|show|view|open|check|get|list|ls|dir|status|state|health|"
    r"git|diff|log|tail|head|print|display|what|where|when|how|is|are|was|were|"
    r"does|do|did|can|could|should|would|will)\b",
    re.IGNORECASE,
)
_MULTI_CLAUSE_RE = re.compile(r"[,;]|(?:\band\b|\bor\b|\bthen\b|\bafter\b|\bbefore\b)", re.IGNORECASE)


def _classify_heuristic(prompt: str, default_effort: str = "") -> str:
    """Heuristic Turn-1 classifier (0ms): fast_path → none, bg_review → low, short-command → low, else default.

    Returns effort level string. Never raises; degrades to ``default_effort`` (or the
    module-level fallback) on any error.

    Note: on ``hermes-brain`` (and other _HIGH_REASONING_LOCAL_MODELS) a classified
    ``medium`` keeps ``wire_effort="high"`` via the DRM-14 sanitizer and only selects
    ``thinking_budget_tokens=1024`` — the heuristic tier never needs to special-case it.
    """
    fallback = (default_effort or "").strip().lower() or DEFAULT_TURN1_EFFORT_FALLBACK
    try:
        cleaned = _strip_injected_prompt_wrappers(prompt or "").strip()
        if not cleaned:
            return fallback

        # Fast path: exact match against known trivial prompts.
        if cleaned.lower() in FAST_NONE_PROMPTS:
            return "none"

        # Background review: always low.
        if _is_background_review(cleaned):
            return "low"

        # Short-command tier: single-clause, <120 chars, starts with read/status/git verb → low.
        if len(cleaned) < 120 and not _MULTI_CLAUSE_RE.search(cleaned) and _SHORT_COMMAND_RE.match(cleaned):
            return "low"

        # Fallback to configured default.
        return fallback
    except Exception as exc:
        logger.debug("Heuristic classifier error: %s", exc)
        return fallback


# DRM-18: Embedding classifier (~5-15ms) — cosine k-NN against triage centroids.
_CENTROIDS_CACHE: Optional[Dict[str, Any]] = None
_CENTROIDS_MTIME_NS: int = 0


def _load_centroids() -> Optional[Dict[str, Any]]:
    """Load triage centroids from JSON, cached by mtime_ns. Returns None on error."""
    global _CENTROIDS_CACHE, _CENTROIDS_MTIME_NS
    try:
        if not CENTROIDS_FILE.exists():
            return None
        mtime_ns = CENTROIDS_FILE.stat().st_mtime_ns
        if _CENTROIDS_CACHE is not None and _CENTROIDS_MTIME_NS == mtime_ns:
            return _CENTROIDS_CACHE
        with open(CENTROIDS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and "centroids" in data:
            _CENTROIDS_CACHE = data
            _CENTROIDS_MTIME_NS = mtime_ns
            return data
    except Exception as exc:
        logger.debug("Failed to load centroids: %s", exc)
    return None


def _cosine_similarity(a: List[float], b: List[float]) -> float:
    """Cosine similarity between two vectors. Returns 0.0 on error."""
    try:
        if len(a) != len(b) or not a:
            return 0.0
        dot = sum(x * y for x, y in zip(a, b))
        norm_a = sum(x * x for x in a) ** 0.5
        norm_b = sum(y * y for y in b) ** 0.5
        if norm_a == 0 or norm_b == 0:
            return 0.0
        return dot / (norm_a * norm_b)
    except Exception:
        return 0.0


def _extract_embedding_vector(raw: Any) -> List[float]:
    """Defensively extract a flat float vector from an embedding response field.

    Handles both flat ``[f, f, ...]`` and nested ``[[f, f, ...]]`` shapes (some
    servers wrap single-input embeddings in an extra list level). Returns [] on
    anything unusable.
    """
    if not isinstance(raw, list) or not raw:
        return []
    first = raw[0]
    if isinstance(first, list):
        raw = first
    vec: List[float] = []
    for x in raw:
        if isinstance(x, (int, float)) and not isinstance(x, bool):
            vec.append(float(x))
        else:
            return []
    return vec


def _classify_embedding(prompt: str, default_effort: str = "") -> tuple[str, float, str]:
    """Embedding-based Turn-1 classifier (~5-15ms): POST to :1236, cosine similarity vs centroids.

    Returns ``(effort, latency_ms, source)`` where source is ``"embedding_knn"`` on
    success or ``"heuristic"`` when the endpoint failed/timed out and we degraded.
    HARD failure policy (design §4.4): unreachable / error / >500ms timeout degrades
    immediately to the heuristic tier — never blocks the turn.
    """
    fallback = (default_effort or "").strip().lower() or DEFAULT_TURN1_EFFORT_FALLBACK
    t0 = time.time()
    try:
        # Truncate prompt to 800 chars (DRM-10).
        bounded_prompt = _truncate_for_classifier(prompt)

        # POST to embedding endpoint (read-only inference; no service lifecycle actions).
        payload = {"model": EMBEDDING_MODEL, "input": [bounded_prompt]}
        req = urllib.request.Request(
            EMBEDDING_ENDPOINT,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=EMBEDDING_TIMEOUT_S) as resp:
            res = json.loads(resp.read().decode("utf-8"))

        # Parse response defensively: the server may return an OpenAI-style
        # {"data": [{"embedding": [...]}]} envelope or a bare list of vectors.
        if isinstance(res, dict):
            data = res.get("data")
        elif isinstance(res, list):
            data = res
        else:
            data = None
        if not isinstance(data, list) or not data:
            raise ValueError("Invalid embedding response")
        prompt_emb = _extract_embedding_vector(data[0].get("embedding") if isinstance(data[0], dict) else data[0])
        if not prompt_emb:
            raise ValueError("Invalid embedding vector")

        # Load centroids (mtime_ns-cached) and pick the closest effort centroid.
        centroids_data = _load_centroids()
        if not centroids_data:
            raise ValueError("Centroids not available")

        centroids = centroids_data.get("centroids", {})
        best_effort = fallback
        best_sim = -1.0
        for effort, centroid in centroids.items():
            vec = _extract_embedding_vector(centroid)
            if not vec:
                continue
            sim = _cosine_similarity(prompt_emb, vec)
            if sim > best_sim:
                best_sim = sim
                best_effort = str(effort).strip().lower() or fallback

        dt_ms = (time.time() - t0) * 1000.0
        return best_effort, dt_ms, "embedding_knn"

    except Exception as exc:
        # Hard failure policy: degrade to heuristic immediately, never block the turn.
        logger.debug("Embedding classifier failed, degrading to heuristic: %s", exc)
        dt_ms = (time.time() - t0) * 1000.0
        return _classify_heuristic(prompt, fallback), dt_ms, "heuristic"


def _resolve_classifier_settings(plugin_settings: Optional[Dict[str, Any]]) -> tuple[str, str]:
    """Resolve ``(classifier_mode, default_turn1_effort)`` for DRM-18.

    Priority: plugin settings (``plugins.entries.dynamic-request-modifier.settings``
    in the profile config.yaml) → env vars → legacy defaults (``llm`` / ``medium``).
    An unknown ``classifier_mode`` logs a warning and degrades to ``llm``; an unknown
    ``default_turn1_effort`` degrades to ``medium``. Never raises.
    """
    settings = plugin_settings if isinstance(plugin_settings, dict) else {}
    raw_mode = settings.get("classifier_mode")
    if raw_mode is None or str(raw_mode).strip() == "":
        raw_mode = os.environ.get("DYNAMIC_REQUEST_MODIFIER_CLASSIFIER_MODE", "")
    mode = str(raw_mode or "").strip().lower()
    if not mode:
        mode = DEFAULT_CLASSIFIER_MODE
    if mode not in VALID_CLASSIFIER_MODES:
        logger.warning(
            "dynamic_request_modifier: unknown classifier_mode %r, falling back to %s",
            mode,
            DEFAULT_CLASSIFIER_MODE,
        )
        mode = DEFAULT_CLASSIFIER_MODE

    raw_effort = settings.get("default_turn1_effort")
    if raw_effort is None or str(raw_effort).strip() == "":
        raw_effort = os.environ.get("DYNAMIC_REQUEST_MODIFIER_DEFAULT_TURN1_EFFORT", "")
    effort = str(raw_effort or "").strip().lower()
    if effort not in EFFORT_BUDGETS:
        if effort:
            logger.warning(
                "dynamic_request_modifier: unknown default_turn1_effort %r, falling back to %s",
                raw_effort,
                DEFAULT_TURN1_EFFORT_FALLBACK,
            )
        effort = DEFAULT_TURN1_EFFORT_FALLBACK
    return mode, effort


def _classify_turn1(prompt: str, mode: str, default_effort: str = "") -> tuple[str, float, str]:
    """DRM-18 dispatcher: route Turn-1 classification by ``mode``.

    Returns ``(effort, latency_ms, source)`` with source ∈
    {``heuristic``, ``embedding_knn``, ``classifier_endpoint``}. Unknown modes
    resolve to the legacy ``llm`` path (``classifier_endpoint``).
    """
    if mode == "heuristic":
        return _classify_heuristic(prompt, default_effort), 0.0, "heuristic"
    if mode == "embedding":
        return _classify_embedding(prompt, default_effort)
    # Legacy path (:1237 classifier endpoint / PluginContext.llm) — A-B baseline.
    effort, dt = _classify_effort(prompt)
    return effort, dt, "classifier_endpoint"


def _log_triage(prompt: str, effort: str, dt_ms: float, source: str, session_id: str = "") -> None:
    try:
        audit_file = _get_audit_log_file()
        audit_file.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "session_id": session_id,
            "prompt": prompt[:200],
            "effort": effort,
            "latency_ms": round(dt_ms, 2),
            "source": source
        }
        with open(audit_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as exc:
        logger.debug("Failed to write triage audit log: %s", exc)


def _log_audit_event(event: str, **fields: Any) -> None:
    """Append a non-triage event (e.g. DRM-11 model invalidation) to the audit JSONL."""
    try:
        audit_file = _get_audit_log_file()
        audit_file.parent.mkdir(parents=True, exist_ok=True)
        entry: Dict[str, Any] = {"timestamp": datetime.now(timezone.utc).isoformat(), "event": event}
        entry.update(fields)
        with open(audit_file, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry) + "\n")
    except Exception as exc:
        logger.debug("Failed to write audit event %s: %s", event, exc)


def _last_tool_had_error(messages: List[Dict[str, Any]]) -> bool:
    """Check trailing tool result messages since the last assistant turn for errors."""
    for msg in reversed(messages):
        role = msg.get("role")
        if role != "tool":
            break
        content = msg.get("content")
        text = content if isinstance(content, str) else json.dumps(content or "")
        if _TOOL_ERROR_RE.search(text):
            return True
    return False


def _apply_effort(request: Dict[str, Any], effort: str, provider: str = "", model: str = "") -> Dict[str, Any]:
    """Set reasoning controls: preserve KV prefix on local/llama-server via thinking_budget_tokens only."""
    # Apply persisted effort remapping cache (manual overrides + auto-detected entries, DRM-12/DRM-13).
    # The cache takes precedence; static EFFORT_REMAP env rules are a fallback when nothing is cached.
    remapped = _apply_remap_cache(model, effort)
    if remapped == effort:
        remapped = _remap_effort_for_model(model, effort)
    effort = remapped
    if (provider or "").lower() in _LOCAL_EXTRA_BODY_PROVIDERS:
        # Keep system-prompt template tokens invariant across Turn 1 and follow-ups so KV prefix reuse stays ~99%.
        # Normalize wire reasoning_effort for Qwen4-35B-A3B compatibility (DRM-14): never emit "medium".
        if isinstance(request.get("reasoning"), dict):
            request.pop("reasoning", None)
        target_m = model or str(request.get("model") or "")
        if "reasoning_effort" in request:
            mapped = _remap_local_wire_effort(target_m, str(request.get("reasoning_effort") or ""))
            if mapped is None:
                request.pop("reasoning_effort", None)
            else:
                request["reasoning_effort"] = mapped
        extra_body = dict(request.get("extra_body") or {})
        if isinstance(extra_body.get("reasoning"), dict):
            extra_body.pop("reasoning", None)
        if "reasoning_effort" in extra_body:
            eb_raw = str(extra_body.get("reasoning_effort") or "").strip().lower()
            eb_mapped = _remap_local_wire_effort(target_m, eb_raw)
            if eb_raw in ("auto", "medium", "minimal", "none", "off") or eb_mapped is None:
                extra_body.pop("reasoning_effort", None)
            else:
                extra_body["reasoning_effort"] = eb_mapped
        extra_body["thinking_budget_tokens"] = EFFORT_BUDGETS.get(effort, 1024)
        ctk = dict(extra_body.get("chat_template_kwargs") or {})
        ctk["enable_thinking"] = True
        auto_disable = _thinking_with_tools_flag()
        if auto_disable is not None:
            ctk["auto_disable_thinking_with_tools"] = auto_disable
        extra_body["chat_template_kwargs"] = ctk
        request["extra_body"] = extra_body
        return {"request": request}

    request["reasoning_effort"] = effort
    return {"request": request}


def _apply_pinned_effort(
    request: Dict[str, Any],
    pinned: str,
    provider: str = "",
    model: str = "",
) -> Optional[Dict[str, Any]]:
    """DRM-16 Stage 2: apply a profile-pinned effort with NO triage classifier and NO audit write.

    Ordering contract (design §4.2):
    - ``none``/``off``: set ``chat_template_kwargs.enable_thinking = False`` and strip
      ``reasoning_effort`` (Qwen4 thinking-disable path); the DRM-14 sanitizer performs
      the stripping once thinking is explicitly disabled.
    - ``minimal``/``low``/``medium``/``high``: run the existing DRM-14 sanitizer first,
      then inject the exact ``thinking_budget_tokens`` (384/384/1024/2048) and
      ``enable_thinking: true``. ``minimal`` maps to 384 per design §4.2 — the repo
      spec contains no override for it.
    - Unknown levels degrade to sanitize-only (DRM-14); no budget is injected.
    Non-local providers are never touched here (Stage 2 is local-only).
    """
    if (provider or "").lower() not in _LOCAL_EXTRA_BODY_PROVIDERS:
        return None

    if pinned in ("none", "off"):
        extra_body = request.get("extra_body")
        if not isinstance(extra_body, dict):
            extra_body = {}
            request["extra_body"] = extra_body
        ctk = extra_body.get("chat_template_kwargs")
        if not isinstance(ctk, dict):
            ctk = {}
            extra_body["chat_template_kwargs"] = ctk
        already_disabled = ctk.get("enable_thinking") is False
        ctk["enable_thinking"] = False
        # DRM-14 sanitizer strips reasoning_effort (top-level + extra_body) and nested
        # reasoning dicts when enable_thinking is explicitly False.
        sanitized = _sanitize_local_wire_effort(request, provider, model)
        return {"request": request} if (sanitized is not None or not already_disabled) else None

    budget = _PINNED_THINKING_BUDGETS.get(pinned)
    if budget is None:
        # Unknown pinned level: degrade to sanitize-only (DRM-14), no budget injection.
        return _sanitize_local_wire_effort(request, provider, model)

    # Run the existing DRM-14 sanitizer first (normalizes the CustomProfile "medium"
    # default and applies model remaps), then inject the pinned budget.
    _sanitize_local_wire_effort(request, provider, model)
    extra_body = request.get("extra_body")
    if not isinstance(extra_body, dict):
        extra_body = {}
        request["extra_body"] = extra_body
    extra_body["thinking_budget_tokens"] = budget
    ctk = extra_body.get("chat_template_kwargs")
    if not isinstance(ctk, dict):
        ctk = {}
        extra_body["chat_template_kwargs"] = ctk
    ctk["enable_thinking"] = True
    return {"request": request}


def _apply_stage1_params(
    request: Dict[str, Any],
    settings: Dict[str, Any],
    provider: str = "",
    user_prompt: str = "",
) -> None:
    """Stage 1: inject sampling parameters and DRM-17 gate hints from plugin settings.

    Top-level params (all providers): temperature, top_p, presence_penalty, frequency_penalty, max_tokens.
    Extra_body params (all providers): top_k, min_p, repeat_penalty.
    Gate hints (local providers only): x_priority, x_queue_timeout, cache_prompt.
    DRM-17 auto-tag: background-review threads/prompts get x_priority="background"
    (local only), applied last so it wins over a settings-provided x_priority.

    Modifies request in-place. Never raises; missing settings are a no-op for params,
    but the background auto-tag still applies.
    """
    is_local = (provider or "").lower() in _LOCAL_EXTRA_BODY_PROVIDERS
    # DRM-17: background-review threads OR prompts are yieldable work (same
    # detection the classifier flow uses, so both signals agree).
    bg_review = _is_background_review(user_prompt)

    if not settings:
        # No settings-driven params, but the DRM-17 background auto-tag still applies.
        if is_local and bg_review:
            extra_body = request.get("extra_body")
            if not isinstance(extra_body, dict):
                extra_body = {}
                request["extra_body"] = extra_body
            extra_body["x_priority"] = "background"
        return

    # Top-level sampling params (all providers)
    for key in ("temperature", "top_p", "presence_penalty", "frequency_penalty", "max_tokens"):
        if key in settings:
            request[key] = settings[key]

    # Extra_body sampling params (all providers)
    extra_body = request.get("extra_body")
    if not isinstance(extra_body, dict):
        extra_body = {}
        request["extra_body"] = extra_body

    for key in ("top_k", "min_p", "repeat_penalty"):
        if key in settings:
            extra_body[key] = settings[key]

    # DRM-17 gate hints (local providers only — never for remote/cloud)
    if is_local:
        for key in ("x_priority", "x_queue_timeout", "cache_prompt"):
            if key in settings:
                extra_body[key] = settings[key]
        # DRM-17 auto-tag: background-review work is yieldable — applied last
        # so it overrides any settings-provided x_priority.
        if bg_review:
            extra_body["x_priority"] = "background"


def _on_llm_request(request: Dict[str, Any], **context: Any) -> Optional[Dict[str, Any]]:
    provider = str(context.get("provider") or "").strip().lower()
    target_model = str(context.get("model") or request.get("model") or "").strip()

    # Extract the last user message early (DRM-17 bg auto-tag needs it; the
    # classifier flow below reuses the same value).
    messages = request.get("messages") or []
    raw_user_prompt = ""
    for msg in reversed(messages):
        if msg.get("role") == "user":
            content = msg.get("content")
            if isinstance(content, str):
                raw_user_prompt = content.strip()
            elif isinstance(content, list):
                parts = [
                    part.get("text", "").strip()
                    for part in content
                    if isinstance(part, dict) and part.get("type") == "text"
                ]
                raw_user_prompt = " ".join(p for p in parts if p)
            break
    user_prompt = _strip_injected_prompt_wrappers(raw_user_prompt)

    # DRM-16 gate order (design §4.2): 1) explicit wire overrides win — if the caller
    # already set a non-default effort level or disabled thinking, sanitize-only (DRM-14)
    # and never re-inject; 2) skipped models sanitize-only; 3) a pinned profile effort
    # takes the Stage 2 bypass — no triage classifier, no audit JSONL; 4) unpinned
    # requests fall through to the unchanged turn-cache/classifier flow. On local/custom
    # providers Hermes's CustomProfile fills reasoning_effort="medium" when unset, so
    # "medium" is an allowed default here (DRM-14 sanitizes it downstream).
    allowed_defaults = ("", "auto", "medium") if provider in _LOCAL_EXTRA_BODY_PROVIDERS else ("", "auto")
    wire_effort = str(request.get("reasoning_effort") or "").strip().lower()
    if wire_effort not in allowed_defaults:
        return _sanitize_local_wire_effort(request, provider, target_model)
    extra_body = request.get("extra_body") or {}
    raw_eb_effort = extra_body.get("reasoning_effort") if isinstance(extra_body, dict) else ""
    eb_effort = str(raw_eb_effort or "").strip().lower()
    if eb_effort not in allowed_defaults:
        return _sanitize_local_wire_effort(request, provider, target_model)
    if isinstance(extra_body, dict):
        ctk = extra_body.get("chat_template_kwargs") or {}
        if isinstance(ctk, dict) and ctk.get("enable_thinking") is False:
            return _sanitize_local_wire_effort(request, provider, target_model)
    if target_model and _should_skip_model(target_model):
        return _sanitize_local_wire_effort(request, provider, target_model)
    pinned_effort, _plugin_settings = _load_profile_config(context)
    # DRM-17 Stage 1: merge gate hints + sampling params into the wire request
    # (local providers only for gate hints) before effort logic runs.
    _apply_stage1_params(request, _plugin_settings, provider, user_prompt)
    if pinned_effort:
        return _apply_pinned_effort(request, pinned_effort, provider, target_model)

    session_id = str(context.get("session_id") or "")
    turn_id = str(context.get("turn_id") or "")
    cache_key = (session_id, turn_id) if turn_id else None

    # 2. Tool-loop phase awareness: reuse Turn-1 classification without re-querying classifier.
    #    Keep/escalate effort after tool errors; step down cleanly based on CLEAN_FOLLOWUP_MODE.
    base_effort: Optional[str] = None
    if cache_key:
        with _STATE_LOCK:
            if cache_key in _TURN_EFFORT_CACHE:
                base_effort = _TURN_EFFORT_CACHE[cache_key]
                _TURN_EFFORT_CACHE.move_to_end(cache_key)

    if base_effort is not None:
        had_error = _last_tool_had_error(messages)
        if had_error:
            effort = "low" if base_effort == "none" else base_effort
        elif CLEAN_FOLLOWUP_MODE == "none":
            effort = "none"
        elif CLEAN_FOLLOWUP_MODE == "low":
            effort = "low" if base_effort in ("high", "medium") else base_effort
        else:
            if base_effort in ("high", "medium"):
                effort = "low"
            else:
                effort = "none"
        logger.info(
            "dynamic_request_modifier: followup session=%s model=%s base=%s effort=%s budget=%s enable_thinking=%s thinking_with_tools=%s had_error=%s mode=%s",
            session_id,
            target_model or "-",
            base_effort,
            effort,
            EFFORT_BUDGETS.get(effort, 1024),
            True if provider in _LOCAL_EXTRA_BODY_PROVIDERS else effort != "none",
            THINKING_WITH_TOOLS.strip().lower(),
            had_error,
            CLEAN_FOLLOWUP_MODE,
        )
        return _apply_effort(request, effort, provider, target_model)

    # user_prompt was extracted at the top of this function (DRM-17 needs it
    # before the gate order); keep the empty-prompt sanitize-only gate here.
    if not user_prompt:
        return _sanitize_local_wire_effort(request, provider, target_model)

    dt = 0.0
    # DRM-18: resolve the pluggable Turn-1 classifier mode from profile settings
    # (classifier_mode / default_turn1_effort), env fallback, then legacy "llm"/"medium".
    classifier_mode, turn1_default_effort = _resolve_classifier_settings(_plugin_settings)
    # 4. Bypass classifier and audit log for automated background memory/skill reviews
    if _is_background_review(user_prompt):
        if provider not in _LOCAL_EXTRA_BODY_PROVIDERS:
            return None
        effort = "low"
        source = "bg_review"
    else:
        clean_lower = user_prompt.lower()
        clean_trimmed = clean_lower.rstrip("!.?,").strip()
        # 5. Fast path for trivial greetings and commands (0ms)
        if clean_lower in FAST_NONE_PROMPTS or clean_trimmed in FAST_NONE_PROMPTS or len(clean_lower) < 8:
            effort = "none"
            source = "fast_path"
            _log_triage(user_prompt, effort, 0.0, source, session_id)
        else:
            # 6. DRM-18: route through the configured classifier mode.
            #    heuristic -> 0ms regex tier; embedding -> :1236 cosine similarity
            #    (degrades to heuristic on any failure); llm -> legacy :1237 path.
            try:
                effort, dt, source = _classify_turn1(user_prompt, classifier_mode, turn1_default_effort)
                _log_triage(user_prompt, effort, dt, source, session_id)
            except Exception as exc:
                logger.warning("Dynamic request classification failed (%s), falling back to default", exc)
                effort = turn1_default_effort
                source = "fallback"

    logger.info(
        "dynamic_request_modifier: turn1 session=%s model=%s provider=%s effort=%s budget=%s enable_thinking=%s thinking_with_tools=%s source=%s classifier_mode=%s latency_ms=%.1f",
        session_id,
        target_model or "-",
        provider or "-",
        effort,
        EFFORT_BUDGETS.get(effort, 1024),
        True if provider in _LOCAL_EXTRA_BODY_PROVIDERS else effort != "none",
        THINKING_WITH_TOOLS.strip().lower(),
        source,
        classifier_mode,
        dt,
    )

    if cache_key:
        with _STATE_LOCK:
            _TURN_EFFORT_CACHE[cache_key] = effort
            _TURN_EFFORT_CACHE.move_to_end(cache_key)
            _TURN_EFFORT_MODEL[cache_key] = target_model
            while len(_TURN_EFFORT_CACHE) > _MAX_TURN_CACHE:
                _evicted_key, _ = _TURN_EFFORT_CACHE.popitem(last=False)
                _TURN_EFFORT_MODEL.pop(_evicted_key, None)

    return _apply_effort(request, effort, provider, target_model)


def _handle_triage_command(raw_args: str) -> str:
    argv = raw_args.strip().split()
    cmd = argv[0] if argv else "status"

    if cmd == "test" and len(argv) > 1:
        test_prompt = " ".join(argv[1:])
        mode, default_effort = _resolve_classifier_settings(_load_profile_config()[1])
        effort, dt, source = _classify_turn1(test_prompt, mode, default_effort)
        return (
            f"Triage test result for: '{test_prompt}'\n"
            f"Effort: **{effort.upper()}** (in {dt:.1f} ms)\n"
            f"Mode: `{mode}` | Source: `{source}`"
        )

    audit_file = _get_audit_log_file()
    if not audit_file.exists():
        return "Dynamic Request Modifier is active. No audit entries recorded yet."

    counts: Dict[str, int] = {"none": 0, "low": 0, "medium": 0, "high": 0}
    total = 0
    recent = []
    with open(audit_file, "r", encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
                eff = entry.get("effort", "medium")
                counts[eff] = counts.get(eff, 0) + 1
                total += 1
                recent.append(entry)
            except Exception:
                continue

    mode, _default = _resolve_classifier_settings(_load_profile_config()[1])
    out = [f"**Dynamic Request Modifier Summary** (Total Classified: {total}, Mode: {mode})"]
    for k, v in counts.items():
        pct = (v / total * 100) if total else 0
        out.append(f"- {k.upper():6s}: {v} ({pct:.1f}%)")

    out.append("\n**Recent Classifications:**")
    for r in recent[-5:]:
        out.append(f"- [{r.get('effort', '').upper()}] ({r.get('latency_ms', 0)}ms): {r.get('prompt', '')[:60]}...")

    return "\n".join(out)


def register(ctx) -> None:
    global _PLUGIN_CTX
    _PLUGIN_CTX = ctx
    if hasattr(ctx, "register_auxiliary_task"):
        ctx.register_auxiliary_task(
            AUX_TASK,
            display_name="Dynamic Request Modifier",
            description="Fast classifier for dynamic outbound LLM request parameter tuning.",
            inherit_from="triage_specifier",
            defaults={"timeout": 2},
        )
    ctx.register_middleware("llm_request", _on_llm_request)
    ctx.register_middleware("llm_execution", _on_llm_response)
    ctx.register_command("triage", handler=_handle_triage_command, description="Inspect dynamic request modifier statistics or test prompt classification.")
