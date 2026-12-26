"""
app/utils/launch_preflight.py: what a launch stanza cannot find, without
running it.
"""
from __future__ import annotations

import sys

from app.utils.launch_preflight import MAX_BLOCKERS, launch_blockers, launch_config


def test_config_is_normalised_and_extra_keys_dropped():
    cfg = launch_config({"command": " run ", "args": ["a", 2, None, {"x": 1}],
                         "env": {"K": 1, "GONE": None}, "disabled": True})
    assert cfg == {"command": "run", "args": ["a", "2"], "env": {"K": "1"}}


def test_no_command_is_no_config():
    assert launch_config({"args": ["x"]}) is None
    assert launch_config({"command": "  "}) is None
    assert launch_config("python3 x.py") is None
    assert launch_blockers(None) == []


def test_a_stanza_whose_parts_all_exist_has_no_blockers(tmp_path):
    script = tmp_path / "server.py"
    script.write_text("")
    src = tmp_path / "src"
    src.mkdir()
    assert launch_blockers({"command": sys.executable, "args": [str(script), "--mode", "koam"],
                            "env": {"SRC": str(src), "URL": "https://example.com/x", "FLAG": "false"}}) == []


def test_missing_absolute_command(tmp_path):
    gone = tmp_path / "nope" / "launcher"
    assert launch_blockers({"command": str(gone)}) == [f"{gone} does not exist"]


def test_command_not_on_path():
    assert launch_blockers({"command": "ziya-no-such-launcher-xyz"}) == [
        "'ziya-no-such-launcher-xyz' is not on PATH"]


def test_missing_paths_in_args_and_env_are_named_once(tmp_path):
    gone = tmp_path / "upstream" / "servers"
    out = launch_blockers({"command": sys.executable, "args": [str(gone)],
                           "env": {"SRC": str(gone), "OTHER": str(tmp_path / "also-gone")}})
    assert out == [f"{gone} does not exist", f"{tmp_path / 'also-gone'} does not exist"]


def test_home_and_variables_are_expanded(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("ZIYA_TEST_ROOT", str(tmp_path))
    (tmp_path / "here").mkdir()
    assert launch_blockers({"command": sys.executable, "args": ["~/here", "$ZIYA_TEST_ROOT/here"]}) == []
    assert launch_blockers({"command": sys.executable, "args": ["~/gone"]}) == [
        f"{tmp_path / 'gone'} does not exist"]


def test_relative_values_are_not_treated_as_paths():
    assert launch_blockers({"command": sys.executable, "args": ["start-server", "no/such/dir", "-x"]}) == []


def test_the_list_is_capped(tmp_path):
    out = launch_blockers({"command": sys.executable,
                           "args": [str(tmp_path / f"gone{i}") for i in range(MAX_BLOCKERS + 4)]})
    assert len(out) == MAX_BLOCKERS
