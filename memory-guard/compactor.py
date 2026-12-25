"""Pure-stdlib MEMORY.md sanitizer, lock-safe CAS compactor, and archive sinks.

No Hermes runtime imports so unit tests can run anywhere.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

try:
    import fcntl  # POSIX only
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

try:
    import yaml  # type: ignore[import-untyped]
except ImportError:
    yaml = None

DEFAULT_CHAR_LIMIT = 2200

DEFAULT_SETTINGS: Dict[str, Any] = {
    "enabled": True,
    "high_water_pct": 85,
    "target_pct": 68,
    "cooldown_seconds": 300,
    "archive_mode": "hindsight",
    "archive_drop_dir": "",
    "fail_closed": True,
    "strip_corrupt_tokens": True,
    "dry_run": False,
}

CORRUPT_TOKEN_RE = re.compile(
    r"(?:</atem:[^>]*>|</atem:END_OF_TURN>|<\|im_end\|>|<\|endoftext\|>|</tool_call>|</content>|</parameter>)"
)
MANGLED_SEP_RE = re.compile(r"\?§")
PINNED_RE = re.compile(
    r"(?:📌|\[pinned\]|strict rule|never modify|never change|explicit approval|"
    r"don't probe|standing decision|hardline-blocks)",
    re.IGNORECASE,
)
SECRET_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"gho_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|xox[bpas]-[A-Za-z0-9-]{10,}|"
    r"-----BEGIN [A-Z ]*PRIVATE KEY|"
    r"(?i:(?:api[_-]?key|password|passwd|secret|token)\s*[:=]\s*\S{8,}))"
)
STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "not", "but", "only", "all", "can", "has", "have", "had", "its", "use",
    "used", "uses", "via", "when", "then", "also", "into", "over", "after",
    "before", "must", "keep", "run", "runs", "see", "get", "set", "new",
    "old", "now", "more", "most", "same", "each", "both", "any", "per",
    "default", "config", "file", "files", "port", "host", "local", "live",
    "true", "false", "none", "null", "note", "notes", "mode", "line",
})


class MemoryGuardError(RuntimeError):
    """Base error for memory-guard operations."""


class LockTimeoutError(MemoryGuardError):
    """Raised when MEMORY.md.lock cannot be acquired before timeout."""


class ArchiveError(MemoryGuardError):
    """Raised when archiving demoted entries fails."""


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def secret_hit(*texts: str) -> Optional[str]:
    for text in texts:
        m = SECRET_RE.search(text or "")
        if m:
            return m.group(0)[:6] + "…"
    return None


def is_pinned(entry: str) -> bool:
    return bool(PINNED_RE.search(entry or ""))


def split_entries(text: str) -> List[str]:
    return [e.strip() for e in (text or "").split("§") if e.strip()]


def strip_corrupt_tokens(text: str) -> str:
    if not text:
        return text
    out = CORRUPT_TOKEN_RE.sub("", text)
    out = MANGLED_SEP_RE.sub("\n§\n", out)
    out = re.sub(r"[ \t]*\n{2,}[ \t]*§[ \t]*\n{2,}", "\n§\n", out)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out


def sanitize_memory_tool_args(args: Dict[str, Any]) -> Dict[str, Any]:
    """Return ONLY changed top-level fields; never mutate ``old_text`` anchors."""
    if not isinstance(args, dict):
        return {}
    updates: Dict[str, Any] = {}
    for field in ("content", "new_text"):
        val = args.get(field)
        if isinstance(val, str):
            cleaned = strip_corrupt_tokens(val)
            if cleaned != val:
                updates[field] = cleaned
    ops = args.get("operations")
    if isinstance(ops, list):
        new_ops = []
        ops_changed = False
        for op in ops:
            if not isinstance(op, dict):
                new_ops.append(op)
                continue
            op_copy = dict(op)
            for field in ("content", "new_text"):
                val = op_copy.get(field)
                if isinstance(val, str):
                    cleaned = strip_corrupt_tokens(val)
                    if cleaned != val:
                        op_copy[field] = cleaned
                        ops_changed = True
            new_ops.append(op_copy)
        if ops_changed:
            updates["operations"] = new_ops
    return updates


def _read_config_yaml(hermes_home: Path) -> Dict[str, Any]:
    cfg_path = hermes_home / "config.yaml"
    if not cfg_path.is_file():
        return {}
    try:
        raw = cfg_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    if yaml is not None:
        try:
            data = yaml.safe_load(raw) or {}
            return data if isinstance(data, dict) else {}
        except Exception:
            pass
    return {}


def _fallback_parse_int_key(raw: str, section: str, key: str) -> Optional[int]:
    in_section = False
    sec_indent = -1
    for line in raw.splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        stripped = line.strip()
        if indent == 0:
            in_section = stripped == f"{section}:"
            sec_indent = 0
            continue
        if in_section and indent > sec_indent:
            m = re.match(rf"^{re.escape(key)}\s*:\s*(\d+)\s*(?:#.*)?$", stripped)
            if m:
                return int(m.group(1))
    return None


def resolve_memory_char_limit(hermes_home: Path) -> int:
    data = _read_config_yaml(hermes_home)
    mem_cfg = data.get("memory")
    if isinstance(mem_cfg, dict) and mem_cfg.get("memory_char_limit") is not None:
        try:
            val = int(mem_cfg["memory_char_limit"])
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
    cfg_path = hermes_home / "config.yaml"
    if cfg_path.is_file():
        try:
            raw = cfg_path.read_text(encoding="utf-8", errors="replace")
            parsed = _fallback_parse_int_key(raw, "memory", "memory_char_limit")
            if parsed and parsed > 0:
                return parsed
        except OSError:
            pass
    return DEFAULT_CHAR_LIMIT


def _parse_bool(raw: Any, default: bool) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        low = raw.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def load_plugin_settings(
    hermes_home: Path,
    env_overrides: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, Any]:
    settings = dict(DEFAULT_SETTINGS)
    data = _read_config_yaml(hermes_home)
    plugins = data.get("plugins")
    if isinstance(plugins, dict):
        entries = plugins.get("entries")
        if isinstance(entries, dict):
            mg = entries.get("memory-guard")
            if isinstance(mg, dict) and isinstance(mg.get("settings"), dict):
                settings.update(mg["settings"])

    env_map = {
        "MEMORY_GUARD_ENABLED": ("enabled", "bool"),
        "MEMORY_GUARD_HIGH_WATER_PCT": ("high_water_pct", "int"),
        "MEMORY_GUARD_TARGET_PCT": ("target_pct", "int"),
        "MEMORY_GUARD_COOLDOWN_SECONDS": ("cooldown_seconds", "int"),
        "MEMORY_GUARD_ARCHIVE_MODE": ("archive_mode", "str"),
        "MEMORY_GUARD_ARCHIVE_DROP_DIR": ("archive_drop_dir", "str"),
        "MEMORY_GUARD_FAIL_CLOSED": ("fail_closed", "bool"),
        "MEMORY_GUARD_DRY_RUN": ("dry_run", "bool"),
    }
    source_env: Dict[str, Optional[str]] = env_overrides if env_overrides is not None else os.environ  # type: ignore[assignment]
    for env_key, (cfg_key, kind) in env_map.items():
        raw_val = source_env.get(env_key)
        if raw_val is None:
            continue
        if kind == "bool":
            settings[cfg_key] = _parse_bool(raw_val, bool(settings[cfg_key]))
        elif kind == "int":
            try:
                settings[cfg_key] = int(raw_val)
            except ValueError:
                pass
        else:
            settings[cfg_key] = raw_val.strip()

    settings["enabled"] = _parse_bool(settings.get("enabled"), True)
    settings["fail_closed"] = _parse_bool(settings.get("fail_closed"), True)
    settings["strip_corrupt_tokens"] = _parse_bool(settings.get("strip_corrupt_tokens"), True)
    settings["dry_run"] = _parse_bool(settings.get("dry_run"), False)
    settings["high_water_pct"] = max(1, min(100, int(settings.get("high_water_pct", 85))))
    settings["target_pct"] = max(1, min(99, int(settings.get("target_pct", 68))))
    settings["cooldown_seconds"] = max(0, int(settings.get("cooldown_seconds", 300)))
    mode = str(settings.get("archive_mode") or "hindsight").strip().lower()
    if mode not in ("hindsight", "drop_dir", "both", "none"):
        mode = "hindsight"
    settings["archive_mode"] = mode
    settings["archive_drop_dir"] = str(settings.get("archive_drop_dir") or "").strip()
    return settings


@contextlib.contextmanager
def memory_file_lock(path: Path, timeout_s: float = 10.0) -> Iterator[None]:
    """Exclusive lock on ``<path>.lock`` matching Hermes ``MemoryStore``."""
    lock_path = path.with_suffix(path.suffix + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if fcntl is None:
        yield
        return
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    raw_fd = os.open(lock_path, flags, 0o600)
    try:
        if hasattr(os, "fchmod"):
            os.fchmod(raw_fd, 0o600)
        fh = os.fdopen(raw_fd, "r+", encoding="utf-8")
    except Exception:
        os.close(raw_fd)
        raise
    deadline = time.monotonic() + max(0.0, timeout_s)
    acquired = False
    try:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise LockTimeoutError(f"timed out waiting for lock {lock_path}")
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        with contextlib.suppress(OSError):
            fh.close()


def _extract_terms(entry: str) -> Set[str]:
    raw = re.findall(r"\b(?:192\.168\.\d+\.\d+|\.\d{2,3}|[a-z][a-z0-9_.-]{3,})\b", (entry or "").lower())
    return {t for t in raw if t not in STOPWORDS and not t.isdigit()}


def score_entries(entries: List[str], hermes_home: Path, days: int = 14) -> List[int]:
    cp_dir = hermes_home / "agent-checkpoints"
    if not cp_dir.is_dir():
        return [0] * len(entries)
    cutoff = datetime.now() - timedelta(days=days)
    chunks: List[str] = []
    for f in cp_dir.glob("*.md"):
        try:
            if datetime.fromtimestamp(f.stat().st_mtime) >= cutoff:
                chunks.append(f.read_text(encoding="utf-8", errors="replace")[:20000])
        except OSError:
            continue
    corpus = "\n".join(chunks).lower()
    if not corpus:
        return [0] * len(entries)
    return [sum(1 for t in _extract_terms(e) if t in corpus) for e in entries]


def load_hindsight_config(hermes_home: Path) -> Optional[Dict[str, str]]:
    cfg_path = hermes_home / "hindsight" / "config.json"
    if not cfg_path.is_file():
        return None
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    api_url = str(data.get("api_url") or "").strip()
    bank_id = str(data.get("bank_id") or "").strip()
    if not api_url or not bank_id:
        return None
    out = {"api_url": api_url, "bank_id": bank_id}
    api_key = str(data.get("api_key") or os.environ.get("HINDSIGHT_API_KEY") or "").strip()
    if api_key:
        out["api_key"] = api_key
    return out


def archive_to_hindsight(
    hermes_home: Path,
    profile: str,
    entries: List[str],
    *,
    opener: Callable[..., Any] = urllib.request.urlopen,
    timeout: float = 20.0,
) -> int:
    if not entries:
        return 0
    for entry in entries:
        hit = secret_hit(entry)
        if hit:
            raise ArchiveError(f"secret scan failed on demoted entry ({hit})")
    hs = load_hindsight_config(hermes_home)
    if not hs:
        raise ArchiveError("hindsight config missing api_url or bank_id")
    ts = datetime.now(timezone.utc).isoformat(timespec="seconds")
    url = f"{hs['api_url'].rstrip('/')}/v1/default/banks/{hs['bank_id']}/memories"
    payload = {
        "items": [
            {"content": entry, "context": f"hermes-memory-guard:{profile}:{ts}"}
            for entry in entries
        ],
        "async": True,
    }
    headers = {"Content-Type": "application/json"}
    if hs.get("api_key"):
        headers["Authorization"] = f"Bearer {hs['api_key']}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers)
    try:
        with opener(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            if status not in (200, 202):
                raise ArchiveError(f"hindsight HTTP {status}")
    except ArchiveError:
        raise
    except Exception as exc:
        raise ArchiveError(f"hindsight retain failed: {exc}") from exc
    return len(entries)


def _clean_fm_value(value: Any) -> str:
    return re.sub(r"[\r\n]+", " ", str(value or "")).strip()


def archive_to_drop_dir(
    drop_dir: Path,
    profile: str,
    entries: List[str],
    target_name: str = "MEMORY.md",
    *,
    day: Optional[str] = None,
) -> Path:
    if drop_dir.is_symlink():
        raise ArchiveError("archive_drop_dir is a symlink; refusing")
    if not drop_dir.is_dir():
        raise ArchiveError(f"archive_drop_dir does not exist: {drop_dir}")
    day_str = day or datetime.now().date().isoformat()
    lines = [
        "---",
        f"title: {_clean_fm_value(f'memory-guard archive ({profile}) - {target_name}')}",
        "source: memory-guard",
        "author: memory-guard",
        f"as_of: {_clean_fm_value(day_str)}",
        "sensitivity: low",
        f"profile: {_clean_fm_value(profile)}",
        "action: compact",
        f"file: {_clean_fm_value(target_name)}",
        "---",
        "",
        f"Demoted from `{target_name}` (profile: {profile}) on {day_str}:",
        "",
    ]
    for entry in entries:
        stripped = entry.lstrip()
        if stripped.startswith(("- ", "* ")):
            lines.append(stripped)
        else:
            lines.append(f"- {entry}")
    note_text = "\n".join(lines) + "\n"
    hit = secret_hit(note_text)
    if hit:
        raise ArchiveError(f"archive secret scan failed ({hit})")
    ts = datetime.now().strftime("%Y%m%dT%H%M%S%f")
    short_hash = sha256_text(note_text)[:8]
    dest = drop_dir / f"memory-guard-{ts}-{short_hash}.md"
    if os.path.lexists(dest):
        raise ArchiveError(f"archive note already exists: {dest.name}")
    _atomic_write_text(dest, note_text)
    return dest


def _atomic_write_text(path: Path, text: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def build_compaction_prompt(
    profile: str,
    entries: List[str],
    scores: List[int],
    pinned_idx: Set[int],
    target_chars: int,
) -> Tuple[str, str]:
    instructions = (
        "You are a precise memory curator. Return ONLY valid JSON with no markdown fences "
        "or extra commentary, using schema: "
        '{"keep": ["tightened entry", ...], "demote": [{"index": 0, "reason": "..."}]}.'
    )
    blocks = []
    for idx, (entry, score) in enumerate(zip(entries, scores)):
        tag = "PINNED" if idx in pinned_idx else "normal"
        blocks.append(f"[{idx}] ({tag}, recent_hits={score}, chars={len(entry)})\n{entry}")
    total_chars = sum(len(e) for e in entries)
    prompt = (
        f"Compact Hermes profile '{profile}' MEMORY.md from {total_chars} chars down to <= {target_chars} chars.\n\n"
        "Rules:\n"
        "1. NEVER drop or weaken any PINNED entry.\n"
        "2. Prefer keeping entries with higher recent_hits and live operational facts (IPs, ports, paths, rules).\n"
        "3. List stale, historical, or low-use entry indices in 'demote' (they will be archived before removal).\n"
        "4. Tighten kept entries without dropping IPs, ports, paths, SSH keys, or critical constraints.\n"
        "5. Output ONLY the JSON object.\n\n"
        "Entries:\n" + "\n\n".join(blocks)
    )
    return instructions, prompt


def _extract_json_dict(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    text = str(raw or "").strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.IGNORECASE)
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end <= start:
        raise MemoryGuardError(f"no JSON object in LLM response: {text[:200]!r}")
    parsed = json.loads(text[start : end + 1])
    if not isinstance(parsed, dict):
        raise MemoryGuardError("LLM JSON response must be an object")
    return parsed


def append_event(hermes_home: Path, event: Dict[str, Any]) -> None:
    try:
        log_path = hermes_home / "logs" / "memory_guard_events.jsonl"
        log_path.parent.mkdir(parents=True, exist_ok=True)
        record = {"timestamp": datetime.now(timezone.utc).isoformat(), **event}
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record) + "\n")
    except OSError:
        pass


def compact_memory_file(
    hermes_home: Path,
    llm_fn: Callable[[str, str], Any],
    *,
    profile: str = "default",
    settings: Optional[Dict[str, Any]] = None,
    force: bool = False,
    dry_run: Optional[bool] = None,
    hindsight_opener: Callable[..., Any] = urllib.request.urlopen,
) -> Dict[str, Any]:
    cfg = dict(DEFAULT_SETTINGS)
    cfg.update(settings if settings is not None else load_plugin_settings(hermes_home))
    effective_dry_run = cfg["dry_run"] if dry_run is None else bool(dry_run)
    target = hermes_home / "memories" / "MEMORY.md"
    if not target.is_file():
        return {"status": "skipped", "reason": "missing_file"}

    char_limit = resolve_memory_char_limit(hermes_home)
    high_water = int(char_limit * int(cfg["high_water_pct"]) / 100)
    target_chars = int(char_limit * int(cfg["target_pct"]) / 100)

    try:
        with memory_file_lock(target):
            text = target.read_text(encoding="utf-8")
            sha_before = sha256_text(text)
    except LockTimeoutError as exc:
        return {"status": "refused", "reason": str(exc)}

    chars_before = len(text)
    corrupt = bool(CORRUPT_TOKEN_RE.search(text) or MANGLED_SEP_RE.search(text))
    if not force and chars_before < high_water and not corrupt:
        return {
            "status": "skipped",
            "reason": "under_threshold",
            "chars_before": chars_before,
            "char_limit": char_limit,
        }

    entries = split_entries(strip_corrupt_tokens(text))
    if not entries:
        return {"status": "skipped", "reason": "empty_file", "chars_before": chars_before}

    scores = score_entries(entries, hermes_home)
    pinned_idx = {i for i, e in enumerate(entries) if is_pinned(e)}
    instructions, prompt = build_compaction_prompt(profile, entries, scores, pinned_idx, target_chars)

    try:
        raw_out = llm_fn(instructions, prompt)
        parsed = _extract_json_dict(raw_out)
    except Exception as exc:
        result = {"status": "error", "reason": f"llm_failed: {exc}", "chars_before": chars_before}
        append_event(hermes_home, {"event": "compact_error", "profile": profile, **result})
        return result

    kept = [strip_corrupt_tokens(str(x)).strip() for x in (parsed.get("keep") or []) if str(x).strip()]
    if not kept:
        return {"status": "refused", "reason": "empty_keep_list", "chars_before": chars_before}

    demote_meta = parsed.get("demote") or []
    demoted_indices: Set[int] = set()
    demoted_reasons: Dict[int, str] = {}
    for d in demote_meta:
        if not isinstance(d, dict):
            continue
        raw_idx = d.get("index")
        if str(raw_idx).isdigit():
            idx = int(raw_idx)
            if 0 <= idx < len(entries):
                demoted_indices.add(idx)
                demoted_reasons[idx] = str(d.get("reason") or "")
    demoted_indices -= pinned_idx
    demoted_entries = [entries[i] for i in sorted(demoted_indices)]

    new_text = strip_corrupt_tokens("\n§\n".join(kept)).strip()
    for idx in sorted(pinned_idx):
        anchor_terms = sorted(_extract_terms(entries[idx]))[:4]
        if anchor_terms and not any(t in new_text.lower() for t in anchor_terms):
            new_text = f"{new_text}\n§\n{entries[idx]}"

    if secret_hit(new_text):
        return {"status": "refused", "reason": "secret_in_output", "chars_before": chars_before}

    chars_after = len(new_text)
    if chars_after > char_limit:
        return {
            "status": "refused",
            "reason": f"output_over_limit:{chars_after}/{char_limit}",
            "chars_before": chars_before,
            "chars_after": chars_after,
        }
    if chars_after >= chars_before and not corrupt:
        return {
            "status": "skipped",
            "reason": "not_smaller",
            "chars_before": chars_before,
            "chars_after": chars_after,
        }

    if effective_dry_run:
        return {
            "status": "dry_run",
            "chars_before": chars_before,
            "chars_after": chars_after,
            "char_limit": char_limit,
            "kept": len(kept),
            "demoted": len(demoted_entries),
            "demoted_reasons": {str(i): demoted_reasons.get(i, "") for i in sorted(demoted_indices)},
            "pinned": len(pinned_idx),
        }

    archived_hindsight = 0
    archive_note_path: Optional[Path] = None
    archive_error: Optional[str] = None
    archive_mode = str(cfg.get("archive_mode") or "hindsight")
    fail_closed = bool(cfg.get("fail_closed", True))

    try:
        with memory_file_lock(target):
            current = target.read_text(encoding="utf-8")
            if sha256_text(current) != sha_before:
                res = {"status": "aborted", "reason": "concurrent_write", "chars_before": chars_before}
                append_event(hermes_home, {"event": "compact_aborted", "profile": profile, **res})
                return res

            if demoted_entries and archive_mode != "none":
                errors: List[str] = []
                if archive_mode in ("drop_dir", "both"):
                    drop_raw = str(cfg.get("archive_drop_dir") or "").strip()
                    try:
                        if not drop_raw:
                            raise ArchiveError("archive_drop_dir not configured")
                        archive_note_path = archive_to_drop_dir(
                            Path(drop_raw), profile, demoted_entries, target_name=target.name
                        )
                    except (ArchiveError, OSError) as exc:
                        errors.append(str(exc))
                if archive_mode in ("hindsight", "both"):
                    try:
                        archived_hindsight = archive_to_hindsight(
                            hermes_home, profile, demoted_entries, opener=hindsight_opener
                        )
                    except ArchiveError as exc:
                        errors.append(str(exc))
                if errors:
                    if fail_closed:
                        if archive_note_path is not None:
                            with contextlib.suppress(OSError):
                                archive_note_path.unlink()
                        res = {
                            "status": "refused",
                            "reason": f"archive_failed: {'; '.join(errors)}",
                            "chars_before": chars_before,
                        }
                        append_event(hermes_home, {"event": "compact_refused", "profile": profile, **res})
                        return res
                    archive_error = "; ".join(errors)

            try:
                _atomic_write_text(target, new_text)
            except Exception as exc:
                if archive_note_path is not None:
                    with contextlib.suppress(OSError):
                        archive_note_path.unlink()
                res = {
                    "status": "refused",
                    "reason": f"write_failed: {exc}",
                    "chars_before": chars_before,
                }
                append_event(hermes_home, {"event": "compact_refused", "profile": profile, **res})
                return res
    except LockTimeoutError as exc:
        return {"status": "refused", "reason": str(exc)}

    result: Dict[str, Any] = {
        "status": "compacted",
        "chars_before": chars_before,
        "chars_after": chars_after,
        "char_limit": char_limit,
        "kept": len(kept),
        "demoted": len(demoted_entries),
        "pinned": len(pinned_idx),
        "archived_hindsight": archived_hindsight,
        "archive_note": str(archive_note_path) if archive_note_path else None,
    }
    if archive_error:
        result["archive_error"] = archive_error
    append_event(hermes_home, {"event": "compacted", "profile": profile, **result})
    return result
