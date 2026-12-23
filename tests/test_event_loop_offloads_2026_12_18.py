"""Work the stall reports of December 2026 found on the event loop runs off it.

Each test drives the real entry point and records the thread the slow part
ran on.  ``stalls.log.1`` (119 reports, 2026-12-07 to 2026-12-18) had the
loop in: the tool audit log (5), ``validate_relative_path`` under a storage
class (13), ``file_write``'s bookkeeping (2), the tool-list build (3), a
consent wait (3), and several ``ziya-job-wait`` threads mid-read in every
report where the process used more than one core.
"""
import asyncio
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests.test_tool_prep_off_event_loop import project  # noqa: F401 -- fixture


# ── tool audit log ────────────────────────────────────────────────────────

@pytest.fixture
def audit(tmp_path, monkeypatch):
    from app.utils import tool_audit_log as tal
    monkeypatch.setattr(tal, "_LOG_DIR", tmp_path)
    monkeypatch.setattr(tal, "_DISABLED", False)
    tal.flush()
    yield tal
    tal.flush()


def _entries(tmp_path):
    return [json.loads(line) for p in sorted(tmp_path.glob("tool_audit_*.jsonl"))
            for line in p.read_text().splitlines()]


@pytest.mark.asyncio
async def test_an_entry_logged_on_the_loop_is_written_by_another_thread(audit, tmp_path, monkeypatch):
    wrote, real = [], audit._write_line

    def spy(path, line):
        wrote.append(threading.current_thread())
        real(path, line)

    monkeypatch.setattr(audit, "_write_line", spy)
    for n in range(20):
        audit.log_tool_execution("t", {"n": n}, conversation_id="c1")
    audit.log_security_event("hidden_chars_stripped", "t")
    assert audit.flush()
    assert len(wrote) == 21 and threading.main_thread() not in wrote
    assert [e["args"]["n"] for e in _entries(tmp_path)] == [str(n) for n in range(20)]   # in order
    assert len(list(tmp_path.glob("security_*.jsonl"))) == 1


def test_an_entry_logged_off_a_loop_is_in_the_file_when_the_call_returns(audit, tmp_path):
    audit.log_tool_execution("t", {"a": 1}, conversation_id="c1")
    assert [e["eventName"] for e in _entries(tmp_path)] == ["t"]            # no flush needed
    path = next(tmp_path.glob("tool_audit_*.jsonl"))
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


# ── storage ids ───────────────────────────────────────────────────────────

def test_a_plain_storage_id_is_checked_without_resolving_any_path(tmp_path, monkeypatch):
    from app.utils import paths
    (tmp_path / "run.json").write_text("{}")
    monkeypatch.setattr(Path, "resolve", lambda *a, **k: pytest.fail("resolved a path"))
    assert paths.validate_relative_path(str(tmp_path), "run.json")
    assert paths.validate_relative_path(str(tmp_path), "not-there-yet.json")


def test_every_escape_is_still_refused(tmp_path):
    from app.utils import paths
    base, outside = tmp_path / "base", tmp_path / "outside"
    base.mkdir()
    outside.mkdir()
    (outside / "secret.json").write_text("{}")
    os.symlink(outside / "secret.json", base / "link.json")
    os.symlink(outside, base / "dir")
    (base / "sub").mkdir()
    for bad in ("..", "../outside/secret.json", "sub/../../outside", "link.json",
                "dir/secret.json", str(outside / "secret.json")):
        assert not paths.validate_relative_path(str(base), bad), bad
    for good in ("a.json", "sub", "sub/a.json", ".", "sub/../a.json"):
        assert paths.validate_relative_path(str(base), good), good


# ── file_write ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_file_write_records_the_write_off_the_loop(tmp_path, monkeypatch):
    from app.context import set_project_root
    from app.mcp.tools import fileio
    set_project_root(str(tmp_path))
    seen = []
    monkeypatch.setattr(fileio, "_record_auto_context",
                        lambda *a: seen.append(threading.current_thread()) or None)
    tool = fileio.FileWriteTool()
    out = await tool.execute(path=".ziya/note.txt", content="one\n")
    assert not out.get("error"), out
    out = await tool.execute(path=".ziya/note.txt", patch="one", content="two")
    assert not out.get("error"), out
    assert (tmp_path / ".ziya" / "note.txt").read_text() == "two\n"
    assert len(seen) == 2 and threading.main_thread() not in seen           # write and patch


# ── tool list ─────────────────────────────────────────────────────────────

def test_the_tool_list_is_built_off_the_loop(project):  # noqa: F811
    root, _pid = project
    from app.mcp.enhanced_tools import DirectMCPTool
    from app.mcp.tools.fileio import FileReadTool
    from app.streaming_tool_executor import StreamingToolExecutor
    from app.utils.tool_gating import SessionSignals

    ex = StreamingToolExecutor.__new__(StreamingToolExecutor)
    ex.provider = None
    built = []

    def build():
        built.append(threading.get_ident())
        return [DirectMCPTool(FileReadTool())]

    async def run():
        mgr = SimpleNamespace(is_initialized=True, server_configs={})
        with patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
             patch("app.mcp.enhanced_tools.create_secure_mcp_tools", side_effect=build), \
             patch("app.utils.tool_gating.detect_session_signals", return_value=SessionSignals()):
            all_tools, *_ = await ex._load_and_prepare_tools(project_root=root, conversation_id="c1")
        return threading.get_ident(), all_tools

    loop_thread, all_tools = asyncio.run(run())
    assert len(built) == 1 and loop_thread not in built
    assert "file_read" in {t.name for t in all_tools}


def test_the_server_request_path_builds_the_tool_list_off_the_loop():
    src = (Path(__file__).resolve().parents[1] / "app" / "server.py").read_text(encoding="utf-8")
    at = src.index("if time.time() - _mcp_tools_cache_ts > _MCP_TOOLS_CACHE_TTL:")
    refresh = src[at:src.index("mcp_tools = list(_mcp_tools_cache)", at)]
    assert "_mcp_tools_cache = await run_on_turn_executor(" in refresh
    assert "_mcp_tools_cache = create_secure_mcp_tools()" not in refresh


# ── consent wait ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_consent_wait_reads_its_store_off_the_loop(tmp_path, monkeypatch):
    from app.utils.consent_ledger import (ConsentLedger, FileConsentStore,
                                          conversation_request_id)
    ledger = ConsentLedger(FileConsentStore(tmp_path), poll_seconds=0.01)
    rid = conversation_request_id("conv-A", "call-1")
    ledger.open(rid, {"kind": "question", "text": "Ship it?", "choices": ["ship", "hold"]},
                owner_id="conv-A")
    seen, real = [], ledger.store.get

    def get(request_id):
        seen.append(threading.current_thread())
        return real(request_id)

    monkeypatch.setattr(ledger.store, "get", get)
    waiting = asyncio.ensure_future(ledger.await_answer(rid))
    await asyncio.sleep(0.1)
    assert not waiting.done()
    polls = list(seen)                     # the wait's own reads, before this test's
    ledger.record_answer(rid, "approve", answered_by="user")
    assert (await asyncio.wait_for(waiting, 2)).get("decision") == "approve"
    assert len(polls) >= 2 and threading.main_thread() not in polls


# ── a tool result that is not plain text ──────────────────────────────────

@pytest.mark.asyncio
async def test_a_non_text_result_is_sanitized_off_the_loop(tmp_path, monkeypatch):
    """Stall report of 2026-12-19: a result text_result() calls not plain
    text was sanitized on the event loop, and the sanitizer decoded a base64
    PDF in it and ran pdfplumber there."""
    from unittest.mock import AsyncMock
    from tests.test_tool_execution import _make_ctx, _collect_events
    from app.utils import tool_result_sanitizer as trs
    monkeypatch.setattr("app.mcp.signing.verify_tool_result", lambda *a: (True, None))
    monkeypatch.setattr("app.mcp.signing.strip_signature_metadata", lambda result: result)
    # None: no hook vetoes the call (a bare AsyncMock returns a truthy mock).
    monkeypatch.setattr("app.utils.lifecycle_hooks.before_tool", AsyncMock(return_value=None))
    seen, real = [], trs.sanitize_for_context

    def spy(text, *a, **k):
        seen.append(threading.current_thread())
        return real(text, *a, **k)

    monkeypatch.setattr(trs, "sanitize_for_context", spy)
    # The branch is chosen by text_result(); force the non-text side.
    monkeypatch.setattr("app.utils.retained_result_presentation.text_result", lambda r: False)
    manager = AsyncMock()
    # A string result_text: an image block would make it a list, which skips
    # the sanitizer branches entirely.
    manager.call_tool.return_value = {"content": [{"type": "text", "text": "probe text"}]}
    executor = SimpleNamespace(_get_tool_header=lambda *a: "probe",
                               _infer_syntax_hint=lambda *a: "text",
                               _format_tool_result=lambda name, text, args: text)
    ctx = _make_ctx(tool_name="mcp_probe", actual_tool_name="probe", args={},
                    project_root=str(tmp_path), mcp_manager=manager, executor=executor)
    events = await _collect_events(ctx)
    assert any(e["type"] == "tool_result_for_model" for e in events), events
    assert seen, "the non-text branch never sanitized the result"
    assert threading.main_thread() not in seen


# ── context-debug snapshots ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_context_debug_snapshot_is_written_off_the_loop(tmp_path, monkeypatch):
    from app.utils import context_debug as cd
    seen, real = [], cd._persist

    def spy(cid, snap):
        seen.append(threading.current_thread())
        real(cid, snap)

    monkeypatch.setattr(cd, "_persist", spy)
    monkeypatch.setattr(cd, "_debug_dir", lambda: tmp_path)
    cd.record_failure("conv-ctx", 1, error_message="prompt is too long", system_content="s",
                      conversation=[{"role": "user", "content": "x"}], effective_limit=1000)
    assert cd.flush_persist()
    assert seen and threading.main_thread() not in seen
    assert (tmp_path / "conv-ctx.json").is_file()


def test_off_a_loop_the_snapshot_is_on_disk_when_the_call_returns(tmp_path, monkeypatch):
    from app.utils import context_debug as cd
    monkeypatch.setattr(cd, "_debug_dir", lambda: tmp_path)
    cd.record_failure("conv-sync", 1, error_message="x", system_content="s",
                      conversation=[], effective_limit=1000)
    assert (tmp_path / "conv-sync.json").is_file()


# ── task heartbeats ───────────────────────────────────────────────────────

def test_the_heartbeat_writes_off_the_loop_and_skips_throttled_beats():
    src = (Path(__file__).resolve().parents[1] / "app" / "agents" / "task_executor.py").read_text()
    body = src[src.index("    def _heartbeat("):src.index("    # Model-authored progress notes")]
    assert "_heartbeat_writer().submit(_write)" in body
    assert body.index("_last_activity_write") < body.index("_heartbeat_writer().submit")
    from app.agents import task_executor as te
    w = te._heartbeat_writer()
    assert w is te._heartbeat_writer()                         # one writer, so beats stay ordered
    assert w.submit(threading.current_thread).result(2) is not threading.main_thread()


# ── seams in files changed by diff ────────────────────────────────────────

def _src(*parts):
    return (Path(__file__).resolve().parents[1].joinpath(*parts)).read_text(encoding="utf-8")


def test_the_session_signals_are_detected_off_the_loop():
    src = _src("app", "streaming_tool_executor.py")
    at = src.index("_signals = ")
    assert src[at:at + 80].startswith("_signals = await run_on_turn_executor(")


def test_mcp_responses_are_validated_off_the_loop():
    src = _src("app", "mcp", "client.py")
    assert src.count("await asyncio.to_thread(self._validate_and_clean_response, result)") == 2
    assert "= self._validate_and_clean_response(result)" not in src


def test_shadow_spawn_starts_its_host_off_the_loop():
    src = _src("app", "mcp", "tools", "shadow_tools.py")
    assert "await asyncio.to_thread(\n                client.spawn_headless," in src


# ── view_image ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_view_image_reads_the_file_off_the_loop(tmp_path, monkeypatch):
    from app.mcp.tools import diagram_render as dr
    img = tmp_path / "a.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 64)
    monkeypatch.setattr(dr, "_resolve_save_path", lambda raw: img)
    seen, real = [], Path.read_bytes

    def spy(self):
        seen.append(threading.current_thread())
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", spy)
    out = await dr.ViewImageTool().execute(path="a.png")
    assert out["content"][0]["source"]["data"]
    assert seen and threading.main_thread() not in seen


# ── Ziya home, MCP usage stamps ───────────────────────────────────────────

def test_the_ziya_home_is_prepared_once_per_path(tmp_path, monkeypatch):
    from app.utils import paths
    calls = []
    real_chmod = os.chmod
    monkeypatch.setattr(paths.os, "chmod", lambda p, m: calls.append(p) or real_chmod(p, m))
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "h1"))
    for _ in range(5):
        assert paths.get_ziya_home() == tmp_path / "h1"
    assert (tmp_path / "h1").is_dir() and len(calls) == 1
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "h2"))        # a changed ZIYA_HOME is honoured
    assert paths.get_ziya_home() == tmp_path / "h2" and (tmp_path / "h2").is_dir()
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_an_mcp_usage_stamp_is_written_off_the_loop(tmp_path, monkeypatch):
    from app.utils import capability_usage as cu
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    cu._recent.clear()
    seen = []

    class Store:
        def update(self, fn):
            seen.append(threading.current_thread())

    monkeypatch.setattr(cu, "_store", lambda: Store())
    cu.record_mcp_use("srv-x")
    assert cu.flush()
    assert len(seen) == 1 and threading.main_thread() not in seen
    cu._recent.clear()


# ── job waiters ───────────────────────────────────────────────────────────

class _IdleJournal:
    def __init__(self):
        self.reads = 0

    def read(self, from_seq, max_records):
        self.reads += 1
        return {"records": [], "next_seq": from_seq}

    def bounds(self):
        return {"tail_seq": 0}


def _idle_wait(waiter):
    from app.utils.journal_wait import WaitSpec, wait_on_journal
    journal = _IdleJournal()
    out = wait_on_journal(journal, WaitSpec(until={"exit"}, cmd_seq=1, from_seq=1, timeout_ms=1500),
                          waiter=waiter, searchable_text=lambda rec: "")
    assert out["reason"] == "timeout"
    return journal.reads


def test_a_waiter_on_a_quiet_command_polls_less_often():
    from app.utils.journal_wait import PollWaiter
    fixed = _idle_wait(PollWaiter(0.2, max_slice_s=0.2))     # control: the old schedule
    backed_off = _idle_wait(PollWaiter(0.2))
    assert fixed >= 7
    assert backed_off <= 6


def test_the_poll_interval_returns_to_its_base_when_output_arrives():
    from app.utils.journal_wait import PollWaiter
    w = PollWaiter(0.2)
    for _ in range(10):
        w.polled(False)
    assert w.current_s == 1.0
    w.polled(True)
    assert w.current_s == 0.2


def test_a_poll_that_finds_nothing_new_does_not_open_the_journal(tmp_path, monkeypatch):
    import builtins
    from app.shadow import journal as sj
    path = tmp_path / "journal.jsonl"

    def line(seq):
        return json.dumps({"t": "exit", "seq": seq, "ts": "x", "cmd_seq": 1, "code": 0}) + "\n"

    path.write_text(line(1) + line(2))
    reader = sj.JournalReader(str(path))
    page = reader.read(1)
    assert [r["seq"] for r in page["records"]] == [1, 2] and page["next_seq"] == 3
    opens = []

    def counting(*a, **k):
        opens.append(a[0])
        return builtins.open(*a, **k)

    monkeypatch.setattr(sj, "open", counting, raising=False)
    for _ in range(5):
        assert reader.read(3) == {"records": [], "next_seq": 3}
    assert opens == []
    with builtins.open(path, "a") as f:
        f.write(line(3))
    assert [r["seq"] for r in reader.read(3)["records"]] == [3]       # an append is still seen
    assert len(opens) == 1
