"""Tool preparation reads project and conversation state off the event loop
(watchdog dump from an external install, 2026-12-05).

The dump showed the loop thread inside ``_load_and_prepare_tools`` ->
``mcp_filter_for_root`` -> ``project_id_for_root`` ->
``ProjectStorage.get_by_path`` -> ``open``, in a server-started turn.  Ten
Bedrock requests were being sent and all four turn-pool workers were
assembling other conversations' prompts: a chat_spawn fan-out.  A thread
that makes a file call releases the GIL and has to win it back, which costs
up to a switch interval per competing thread, per call.

Measured on a synthetic home with one project seven directories deep:

  * one ``project_id_for_root``: 8 stat, 45 lstat and 2 open calls (the two
    ``Path.resolve`` calls account for the lstats);
  * the four project lookups one turn made on the loop: 4 ms idle, 0.97 s
    beside one CPU-bound thread, 4.4 s beside four.

Two corrections, one test group each:
  1. the file-backed lookups of tool preparation run on the turn pool;
  2. a resolved project id is remembered for two seconds.
"""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.models.project import ProjectCreate
from app.storage.projects import ProjectStorage
from app.utils import bench_prompt as bp
from app.utils import project_tool_modes
from app.utils.paths import get_ziya_home


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A real project record under a temporary Ziya home: ``(root, id)``."""
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "work" / "repo"
    root.mkdir(parents=True)
    project_tool_modes.invalidate()
    getattr(bp, "_pid_cache", {}).clear()
    created = ProjectStorage(get_ziya_home()).create(ProjectCreate(path=str(root), name="repo"))
    yield str(root), created.id
    project_tool_modes.invalidate()
    getattr(bp, "_pid_cache", {}).clear()


# ── 1. tool preparation does not read project state on the event loop ────

def test_tool_preparation_looks_the_project_up_off_the_event_loop(project):
    root, _pid = project
    from app.mcp.enhanced_tools import DirectMCPTool
    from app.mcp.tools.fileio import FileReadTool
    from app.streaming_tool_executor import StreamingToolExecutor
    from app.utils.tool_gating import SessionSignals

    ex = StreamingToolExecutor.__new__(StreamingToolExecutor)
    ex.provider = None  # __init__ skipped; _load_and_prepare_tools reads it
    real = ProjectStorage.get_by_path
    lookups, answered = [], []

    async def run():
        loop = asyncio.get_running_loop()

        def watched(self, path):
            lookups.append(threading.get_ident())
            beat = threading.Event()
            loop.call_soon_threadsafe(beat.set)
            # Bounded, so a lookup made on the loop thread fails instead of
            # hanging: the loop cannot run ``beat.set`` while it is in here.
            answered.append(beat.wait(1))
            return real(self, path)

        mgr = SimpleNamespace(is_initialized=True, server_configs={})
        with patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
             patch("app.mcp.enhanced_tools.create_secure_mcp_tools",
                   return_value=[DirectMCPTool(FileReadTool())]), \
             patch("app.utils.tool_gating.detect_session_signals",
                   return_value=SessionSignals()), \
             patch.object(ProjectStorage, "get_by_path", watched):
            all_tools, bedrock_tools, *_ = await ex._load_and_prepare_tools(
                project_root=root, conversation_id="c1")
        return threading.get_ident(), all_tools, bedrock_tools

    loop_thread, all_tools, bedrock_tools = asyncio.run(run())
    assert lookups, "tool preparation never looked the project up"
    assert loop_thread not in lookups
    assert all(answered), "the event loop ran nothing while the project was looked up"
    # The lookups still decide the tool list: a new project has git gated
    # (project_tool_modes.NEW_PROJECT_TOOL_MODES), which adds the tool.
    assert {"file_read", "git"} <= {t.name for t in all_tools}
    assert "git" in {b["name"] for b in bedrock_tools}


# ── 2. a resolved project id is remembered briefly ───────────────────────

def _count_lookups(monkeypatch):
    calls = []
    real = ProjectStorage.get_by_path
    monkeypatch.setattr(ProjectStorage, "get_by_path",
                        lambda self, path: calls.append(path) or real(self, path))
    return calls


def test_repeated_lookups_of_one_root_read_the_project_once(project, monkeypatch):
    root, pid = project
    calls = _count_lookups(monkeypatch)
    assert [bp.project_id_for_root(root) for _ in range(5)] == [pid] * 5
    assert len(calls) == 1      # was 5: one per caller, per turn and per tool call
    # Briefly: once the entry is older than the limit the record is read again.
    monkeypatch.setattr(bp, "_PID_TTL_SECONDS", 0)
    assert bp.project_id_for_root(root) == pid
    assert len(calls) == 2


def test_a_root_with_no_project_is_not_remembered(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "new"
    root.mkdir()
    calls = _count_lookups(monkeypatch)
    assert bp.project_id_for_root(str(root)) is None
    assert bp.project_id_for_root(str(root)) is None
    assert len(calls) == 2      # the miss was looked up both times
    created = ProjectStorage(get_ziya_home()).create(ProjectCreate(path=str(root), name="new"))
    assert bp.project_id_for_root(str(root)) == created.id


def test_a_remembered_id_belongs_to_one_ziya_home(project, tmp_path, monkeypatch):
    root, pid = project
    assert bp.project_id_for_root(root) == pid
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "other-home"))
    assert bp.project_id_for_root(root) is None
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    assert bp.project_id_for_root(root) == pid


def test_a_failed_lookup_is_not_remembered(project, monkeypatch):
    root, pid = project

    def boom(self, path):
        raise OSError("disk went away")

    with monkeypatch.context() as m:
        m.setattr(ProjectStorage, "get_by_path", boom)
        assert bp.project_id_for_root(root) is None
    assert bp.project_id_for_root(root) == pid
