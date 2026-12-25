"""Tests for memory-guard plugin (pure stdlib + mocked LLM/Hindsight)."""
from __future__ import annotations

import fcntl
import importlib.util
import io
import json
import stat
import sys
import threading
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_memory_guard():
    plugin_dir = Path(__file__).resolve().parent.parent / "memory-guard"
    if "hermes_constants" not in sys.modules:
        sys.modules["hermes_constants"] = SimpleNamespace(get_hermes_home=lambda: "/tmp/hermes-mg-test")
    spec = importlib.util.spec_from_file_location("memory_guard", plugin_dir / "__init__.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _setup_home(tmp_path: Path, mem_text: str, *, limit: int = 500, settings: dict | None = None) -> Path:
    home = tmp_path / "hermes"
    (home / "memories").mkdir(parents=True, exist_ok=True)
    (home / "hindsight").mkdir(parents=True, exist_ok=True)
    (home / "memories" / "MEMORY.md").write_text(mem_text, encoding="utf-8")
    (home / "hindsight" / "config.json").write_text(
        json.dumps({"api_url": "http://127.0.0.1:8888", "bank_id": "test-bank"}),
        encoding="utf-8",
    )
    cfg = [f"memory:\n  memory_char_limit: {limit}\n"]
    if settings:
        cfg.append("plugins:\n  entries:\n    memory-guard:\n      settings:\n")
        for k, v in settings.items():
            cfg.append(f"        {k}: {json.dumps(v)}\n")
    (home / "config.yaml").write_text("".join(cfg), encoding="utf-8")
    return home


class _FakeResp:
    def __init__(self, status: int = 202):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_strip_corrupt_tokens_and_sanitize_args():
    mg = _load_memory_guard()
    c = mg._compactor

    assert c.strip_corrupt_tokens("hello</atem:END_OF_TURN>?§world<|im_end|></tool_call>") == "hello\n§\nworld"
    assert c.strip_corrupt_tokens("clean text") == "clean text"

    updates = c.sanitize_memory_tool_args({
        "action": "patch",
        "old_text": "keep</content>anchor",
        "new_text": "fixed</content>val?§next",
        "content": "entry</parameter>",
        "operations": [
            {"op": "add", "content": "op1<|endoftext|>"},
            {"op": "patch", "old_text": "old</atem:foo>", "new_text": "new</atem:foo>"},
        ],
    })
    assert "old_text" not in updates
    assert updates["new_text"] == "fixedval\n§\nnext"
    assert updates["content"] == "entry"
    assert updates["operations"][0]["content"] == "op1"
    assert updates["operations"][1]["old_text"] == "old</atem:foo>"
    assert updates["operations"][1]["new_text"] == "new"
    assert c.sanitize_memory_tool_args({"action": "add", "content": "clean"}) == {}


def test_pre_tool_call_hook_modifies_only_corrupt_memory(tmp_path, monkeypatch):
    mg = _load_memory_guard()
    home = _setup_home(tmp_path, "baseline")
    monkeypatch.setattr(mg, "_get_home", lambda: home)

    assert mg._on_pre_tool_call("terminal", {"command": "echo </content>"}) is None
    assert mg._on_pre_tool_call("memory", {"action": "add", "content": "clean entry"}) is None
    res = mg._on_pre_tool_call("memory", {"action": "add", "content": "bad</atem:END_OF_TURN>?§next"})
    assert res == {"action": "modify", "args": {"content": "bad\n§\nnext"}}
    assert (home / "logs" / "memory_guard_events.jsonl").is_file()


def test_resolve_memory_char_limit(tmp_path):
    mg = _load_memory_guard()
    c = mg._compactor

    h1 = _setup_home(tmp_path / "a", "x", limit=5000)
    h2 = _setup_home(tmp_path / "b", "x", limit=2500)
    h3 = tmp_path / "empty"
    h3.mkdir()
    assert c.resolve_memory_char_limit(h1) == 5000
    assert c.resolve_memory_char_limit(h2) == 2500
    assert c.resolve_memory_char_limit(h3) == 2200


def test_skip_under_threshold_and_trigger_on_corrupt(tmp_path):
    mg = _load_memory_guard()
    c = mg._compactor

    clean_home = _setup_home(tmp_path / "clean", "short note", limit=1000)
    called = {"n": 0}

    def llm(instr, prompt):
        called["n"] += 1
        return {"keep": ["short"], "demote": []}

    r = c.compact_memory_file(clean_home, llm)
    assert r["status"] == "skipped" and r["reason"] == "under_threshold"
    assert called["n"] == 0

    corrupt_home = _setup_home(tmp_path / "corrupt", "short</atem:END_OF_TURN>?§note", limit=1000)
    r2 = c.compact_memory_file(
        corrupt_home,
        lambda i, p: {"keep": ["short", "note"], "demote": []},
        settings={"archive_mode": "none"},
    )
    assert r2["status"] == "compacted"
    assert "</atem:" not in (corrupt_home / "memories" / "MEMORY.md").read_text()


def test_full_compaction_archives_hindsight_before_write_and_preserves_pinned(tmp_path):
    mg = _load_memory_guard()
    c = mg._compactor

    pinned = "Strict rule: never modify live config without explicit approval."
    hot = "Live service runs on 192.168.1.105:1234 with glimmer15 and kv int8."
    stale = "Old Qwen3.8 tuning notes from months ago " + ("x" * 180)
    mem_text = f"{pinned}\n§\n{hot}\n§\n{stale}"
    home = _setup_home(tmp_path, mem_text, limit=300, settings={"high_water_pct": 80, "target_pct": 50})
    mem_path = home / "memories" / "MEMORY.md"

    events_order = []

    def fake_opener(req, timeout=20.0):
        # Must happen BEFORE MEMORY.md is rewritten!
        assert stale in mem_path.read_text(encoding="utf-8")
        body = json.loads(req.data.decode("utf-8"))
        assert body["items"][0]["content"] == stale
        events_order.append(("hindsight", req.full_url, body))
        return _FakeResp(202)

    # Deliberately try to drop pinned entry [0] and demote stale [2]
    def llm(instr, prompt):
        return {
            "keep": [hot],
            "demote": [{"index": 0, "reason": "try drop pinned"}, {"index": 2, "reason": "stale"}],
        }

    res = c.compact_memory_file(home, llm, profile="default", hindsight_opener=fake_opener)
    assert res["status"] == "compacted", res
    assert res["archived_hindsight"] == 1
    assert res["demoted"] == 1
    assert len(events_order) == 1
    assert events_order[0][1] == "http://127.0.0.1:8888/v1/default/banks/test-bank/memories"
    assert stat.S_IMODE(mem_path.stat().st_mode) == 0o600
    after = mem_path.read_text(encoding="utf-8")
    assert pinned in after
    assert hot in after
    assert stale not in after
    assert (home / "logs" / "memory_guard_events.jsonl").is_file()


def test_drop_dir_and_both_archive_modes(tmp_path):
    mg = _load_memory_guard()
    c = mg._compactor
    inbox = tmp_path / "inbox"
    inbox.mkdir()

    stale = "- Old bullet item " + ("z" * 160)
    hot = "Keep active host 192.168.1.185:8888"
    home = _setup_home(
        tmp_path,
        f"{hot}\n§\n{stale}",
        limit=220,
        settings={"archive_mode": "both", "archive_drop_dir": str(inbox), "high_water_pct": 80},
    )
    res = c.compact_memory_file(
        home,
        lambda i, p: {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]},
        profile="ops",
        hindsight_opener=lambda req, timeout=20.0: _FakeResp(200),
    )
    assert res["status"] == "compacted"
    assert res["archived_hindsight"] == 1
    note = Path(res["archive_note"])
    assert note.parent == inbox
    assert stat.S_IMODE(note.stat().st_mode) == 0o600
    content = note.read_text(encoding="utf-8")
    assert content.startswith("---\n")
    assert "source: memory-guard" in content
    assert "profile: ops" in content
    assert "- - " not in content
    assert stale in content


def test_fail_closed_hindsight_drop_dir_symlink_and_secret(tmp_path):
    mg = _load_memory_guard()
    c = mg._compactor

    hot = "Keep active endpoint"
    stale = "Old history entry " + ("a" * 160)
    mem_text = f"{hot}\n§\n{stale}"

    # 1. Hindsight HTTP 500
    h1 = _setup_home(tmp_path / "h1", mem_text, limit=200)
    def fail_opener(req, timeout=20.0):
        raise urllib.error.HTTPError(req.full_url, 500, "err", {}, io.BytesIO(b""))

    r1 = c.compact_memory_file(
        h1,
        lambda i, p: {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]},
        hindsight_opener=fail_opener,
    )
    assert r1["status"] == "refused" and "archive_failed" in r1["reason"]
    assert (h1 / "memories" / "MEMORY.md").read_text() == mem_text

    # 2. Missing drop_dir
    h2 = _setup_home(
        tmp_path / "h2", mem_text, limit=200,
        settings={"archive_mode": "drop_dir", "archive_drop_dir": str(tmp_path / "missing")},
    )
    r2 = c.compact_memory_file(h2, lambda i, p: {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]})
    assert r2["status"] == "refused" and "archive_failed" in r2["reason"]
    assert (h2 / "memories" / "MEMORY.md").read_text() == mem_text

    # 3. Symlink drop_dir
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    h3 = _setup_home(
        tmp_path / "h3", mem_text, limit=200,
        settings={"archive_mode": "drop_dir", "archive_drop_dir": str(link)},
    )
    r3 = c.compact_memory_file(h3, lambda i, p: {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]})
    assert r3["status"] == "refused" and "symlink" in r3["reason"]
    assert (h3 / "memories" / "MEMORY.md").read_text() == mem_text

    # 4. Secret in demoted entry
    secret_entry = "Old note with sk-" + ("b" * 24) + " " + ("c" * 120)
    h4_text = f"{hot}\n§\n{secret_entry}"
    h4 = _setup_home(tmp_path / "h4", h4_text, limit=200, settings={"archive_mode": "drop_dir", "archive_drop_dir": str(real)})
    r4 = c.compact_memory_file(h4, lambda i, p: {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]})
    assert r4["status"] == "refused" and "secret" in r4["reason"]
    assert (h4 / "memories" / "MEMORY.md").read_text() == h4_text
    assert list(real.iterdir()) == []


def test_fail_open_proceeds_with_archive_error(tmp_path):
    mg = _load_memory_guard()
    c = mg._compactor
    hot = "Keep active endpoint"
    stale = "Old history entry " + ("d" * 160)
    home = _setup_home(
        tmp_path, f"{hot}\n§\n{stale}", limit=200,
        settings={"archive_mode": "drop_dir", "archive_drop_dir": str(tmp_path / "nope"), "fail_closed": False},
    )
    r = c.compact_memory_file(home, lambda i, p: {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]})
    assert r["status"] == "compacted"
    assert "does not exist" in r["archive_error"]
    assert (home / "memories" / "MEMORY.md").read_text() == hot


def test_cas_concurrent_write_aborts(tmp_path):
    mg = _load_memory_guard()
    c = mg._compactor
    hot = "Keep active endpoint"
    stale = "Old history entry " + ("e" * 160)
    home = _setup_home(tmp_path, f"{hot}\n§\n{stale}", limit=200, settings={"archive_mode": "none"})
    mem = home / "memories" / "MEMORY.md"

    def llm_with_race(i, p):
        mem.write_text(mem.read_text() + "\n§\nConcurrent turn edit!", encoding="utf-8")
        return {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]}

    r = c.compact_memory_file(home, llm_with_race)
    assert r["status"] == "aborted" and r["reason"] == "concurrent_write"
    assert "Concurrent turn edit!" in mem.read_text()


def test_memory_file_lock_contention(tmp_path):
    mg = _load_memory_guard()
    c = mg._compactor
    mem = tmp_path / "MEMORY.md"
    mem.write_text("hi")
    lock_path = tmp_path / "MEMORY.md.lock"
    with lock_path.open("a+") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            with pytest.raises(c.LockTimeoutError):
                with c.memory_file_lock(mem, timeout_s=0.15):
                    pass
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def test_dry_run_writes_nothing(tmp_path):
    mg = _load_memory_guard()
    c = mg._compactor
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    hot = "Keep active endpoint"
    stale = "Old history entry " + ("f" * 160)
    mem_text = f"{hot}\n§\n{stale}"
    home = _setup_home(
        tmp_path, mem_text, limit=200,
        settings={"archive_mode": "drop_dir", "archive_drop_dir": str(inbox), "dry_run": True},
    )
    r = c.compact_memory_file(home, lambda i, p: {"keep": [hot], "demote": [{"index": 1, "reason": "old"}]})
    assert r["status"] == "dry_run"
    assert r["demoted"] == 1
    assert list(inbox.iterdir()) == []
    assert (home / "memories" / "MEMORY.md").read_text() == mem_text


def test_post_tool_call_cap_error_and_cooldown(tmp_path, monkeypatch):
    mg = _load_memory_guard()
    home = _setup_home(tmp_path, "small", limit=5000, settings={"cooldown_seconds": 600})
    monkeypatch.setattr(mg, "_get_home", lambda: home)
    mg._IN_FLIGHT.clear()
    mg._LAST_RUN.clear()

    started = threading.Event()
    calls = {"n": 0}

    def fake_worker(h, prof, settings, force):
        calls["n"] += 1
        started.set()
        with mg._STATE_LOCK:
            mg._IN_FLIGHT.discard(str(h.resolve()))

    monkeypatch.setattr(mg, "_run_compact_worker", fake_worker)

    mg._on_post_tool_call("memory", {"error": "would put memory at 5,173/5,000 chars"})
    assert started.wait(timeout=2.0)
    assert calls["n"] == 1

    # Non-forced high-water trigger respects cooldown
    assert mg._maybe_schedule_compact("high_water", force=False) is False
    assert calls["n"] == 1


def test_memory_guard_status_command(tmp_path, monkeypatch):
    mg = _load_memory_guard()
    home = _setup_home(tmp_path, "hello world", limit=5000)
    monkeypatch.setattr(mg, "_get_home", lambda: home)
    out = mg._handle_memory_guard_command("status")
    assert "**memory-guard**" in out
    assert "11/5000 chars" in out
    assert "archive_mode=hindsight" in out
