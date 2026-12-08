"""FileStateManager keeps its file under the Ziya home and never moves or
replaces a file it cannot decrypt.

Found on the 2026-12-04 stall hunt: the path was ``~/.ziya/file_states.json``
whatever ``ZIYA_HOME`` said, and a load that could not decrypt the file moved
it aside as corrupt.  Test runs redirect only ``ZIYA_HOME`` and have no key,
and importing ``app.agents.agent`` constructs a manager, so the running
server's 28 MB state file was renamed to ``.backup.<ts>`` seven times in one
day.  A server restarted while it was moved aside lost every change marker.
"""
import json
import os
from pathlib import Path

import pytest

from app.utils import encryption
from app.utils.file_state_manager import FileStateManager


@pytest.fixture
def homes(tmp_path, monkeypatch):
    home = tmp_path / "home"
    ziya_home = tmp_path / "elsewhere" / "ziya"
    (home / ".ziya").mkdir(parents=True)
    ziya_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("ZIYA_HOME", str(ziya_home))
    return home / ".ziya", ziya_home


def _names(directory: Path):
    return sorted(p.name for p in directory.iterdir())


def test_state_file_is_under_the_ziya_home_not_the_user_home(homes):
    user_dir, ziya_home = homes
    live = user_dir / "file_states.json"
    live.write_bytes(encryption.MAGIC + b"the running server's state")
    m = FileStateManager()
    m.initialize_conversation("c1", {"a.py": "x = 1\n"})
    assert Path(m.state_file) == ziya_home / "file_states.json"
    assert (ziya_home / "file_states.json").exists()            # the save happened, here
    assert _names(user_dir) == ["file_states.json"]              # nothing added, nothing moved
    assert live.read_bytes() == encryption.MAGIC + b"the running server's state"


def test_a_file_this_process_cannot_decrypt_is_left_exactly_as_it_is(homes):
    _, ziya_home = homes
    path = ziya_home / "file_states.json"
    foreign = encryption.MAGIC + b"\x01\x10not-a-key-this-process-has" + os.urandom(64)
    path.write_bytes(foreign)

    m = FileStateManager()
    assert m.conversation_states == {}
    assert m._foreign_state_file is True
    assert _names(ziya_home) == ["file_states.json"]             # no .backup.<ts>
    assert path.read_bytes() == foreign

    # A turn starting in this process must not replace the other process's file.
    m.initialize_conversation("c1", {"a.py": "x = 1\n"})
    m.mark_context_submission("c1")
    m.update_file_state("c1", "a.py", "x = 2\n")
    m._save_state()
    assert "c1" in m.conversation_states                          # in memory it works
    assert path.read_bytes() == foreign
    assert _names(ziya_home) == ["file_states.json"]

    # Once the foreign file is gone this process may write its own.
    path.unlink()
    m._save_state()
    assert path.exists()
    assert "c1" in FileStateManager().conversation_states


def test_plain_text_that_is_not_json_is_still_moved_aside(homes):
    _, ziya_home = homes
    path = ziya_home / "file_states.json"
    path.write_text("{ this is not json")
    m = FileStateManager()
    assert m._foreign_state_file is False
    names = _names(ziya_home)
    assert len(names) == 1 and names[0].startswith("file_states.json.backup.")
    m.initialize_conversation("c1", {"a.py": "x = 1\n"})
    assert path.exists()


def test_saved_state_round_trips(homes):
    m = FileStateManager()
    m.initialize_conversation("c1", {"a.py": "l1\nl2\n"})
    m.mark_context_submission("c1")
    m.update_file_state("c1", "a.py", "l1\nchanged\nadded\n")
    m._save_state()
    again = FileStateManager()
    state = again.conversation_states["c1"]["a.py"]
    assert state.current_content == ["l1", "changed", "added"]
    assert state.line_states == m.conversation_states["c1"]["a.py"].line_states
    assert state.line_states                                      # markers were recorded at all
