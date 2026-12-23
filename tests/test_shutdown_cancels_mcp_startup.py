"""Shutdown during MCP startup must not end with "all systems ready".

2026-12-19: a server whose bind failed shut down while MCP startup was still
connecting chorus_mcp (Midway sign-in).  mcp_manager.shutdown() waits on the
lifecycle lock initialize() holds, so shutdown blocked until every server had
connected; the untracked startup task then logged "MCP ready" and printed
"INITIALIZATION COMPLETE - All systems ready" after "Shutting down
gracefully", and only then was everything disconnected.
"""
from pathlib import Path

SERVER = Path(__file__).parent.parent / "app" / "server.py"


def _src() -> str:
    return SERVER.read_text()


def test_startup_task_handle_is_kept():
    src = _src()
    assert '_startup_state["mcp_init"] = asyncio.create_task(_initialize_mcp_background())' in src, (
        "the MCP startup task is fire-and-forget, so shutdown cannot cancel it")


def test_shutdown_cancels_startup_before_mcp_shutdown():
    src = _src()
    start = src.index('logger.info("🛑 Shutting down gracefully...")')
    body = src[start:]
    cancel = body.find("_mcp_init.cancel()")
    flag = body.find('_startup_state["shutting_down"] = True')
    # The call, not a mention of it in a comment.
    mcp_shutdown = body.find("await asyncio.wait_for(mcp_manager.shutdown()")
    assert mcp_shutdown > 0, "shutdown no longer calls mcp_manager.shutdown() -- update this test"
    assert 0 < flag < mcp_shutdown, "shutting_down is not set before MCP is torn down"
    assert 0 < cancel < mcp_shutdown, (
        "MCP startup is not cancelled before mcp_manager.shutdown(), which then "
        "waits on the lifecycle lock until startup has connected every server")


def test_banner_not_printed_once_shutting_down(monkeypatch, capsys):
    import app.server as s
    monkeypatch.setattr(s, "_mcp_ready", True)
    monkeypatch.setattr(s, "_folder_ready", True)
    monkeypatch.setattr(s, "_completion_banner_shown", False)
    monkeypatch.setattr(s, "_startup_state", {"shutting_down": True})
    s._check_and_print_completion_banner()
    assert "All systems ready" not in capsys.readouterr().out
    # The path runs at all: the same state without shutdown prints it.
    monkeypatch.setattr(s, "_startup_state", {})
    s._check_and_print_completion_banner()
    assert "All systems ready" in capsys.readouterr().out
