import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace


def _load_loop_guard():
    plugin_dir = Path(__file__).resolve().parent.parent / "loop-guard"
    # Provide lightweight stub for hermes_constants if running outside Hermes venv
    if "hermes_constants" not in sys.modules:
        sys.modules["hermes_constants"] = SimpleNamespace(get_hermes_home=lambda: "/tmp/hermes-test")
    spec = importlib.util.spec_from_file_location("loop_guard", plugin_dir / "__init__.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_consecutive_and_window_blocking(tmp_path, monkeypatch):
    lg = _load_loop_guard()
    monkeypatch.setattr(lg, "_events_file", lambda: tmp_path / "loop_guard_events.jsonl")
    lg._SESSION_HISTORY.clear()

    # 1st and 2nd consecutive identical calls allowed
    assert lg._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1") is None
    assert lg._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1") is None

    # 3rd consecutive identical call blocked
    res = lg._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1")
    assert res and res["action"] == "block"

    # Different command resets consecutive streak
    assert lg._on_pre_tool_call("terminal", {"command": "pwd"}, session_id="s1") is None

    # 3rd total in window allowed, 4th blocked
    assert lg._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1") is None
    res2 = lg._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s1")
    assert res2 and res2["action"] == "block"

    # Separate session is isolated
    assert lg._on_pre_tool_call("terminal", {"command": "ls"}, session_id="s2") is None

    summary = lg._handle_loop_guard_command()
    assert "total blocked: 2" in summary
