"""A Task block lists its ledger claims off the event loop.

Stall report of 2026-12-21 (build 0.9.5.2.post7, "event loop did not run a
callback within 3s"): the loop was in ``execute_task_block ->
claims_recorded``, the listing a Task block makes when its stream has
ended.  The first listing after a restart reads the project's whole claims
ledger and verifies every record's signature; later ones walk every claim.
The server had just started, and four background threads (AST hydrate,
summary warm-up, folder scan, venv cleanup) were using the GIL: 3.8 s of
process CPU in 4.0 s.

Measured: 19 us of CPU per claim.  29,220 claims take 0.55 s alone and
2.9 s beside four CPU-bound threads.

The seam is the one tests/test_ledger_task_provenance.py drives:
execute_block -> execute_task_block -> a stand-in stream that calls the
real ledger_record tool -> the ledger -> the task's artifact.
"""
import asyncio
import threading
import time
from unittest.mock import patch

import pytest

import app.utils.evidence.service as svc
from app.agents.block_executor import ExecutionContext, execute_block
from app.models.task_card import Block
from app.utils.evidence import store as st

CLAIM = "ns.s1.errors"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    st._key_cache.clear()
    st._ledgers.clear()


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    (p / "r.csv").write_text("x\n1\n")
    return p


class _RecordsOneClaim:
    """Stands in for the model: records one claim through the real tool."""
    loop_thread = None

    def __init__(self, *a, **k):
        pass

    async def stream_with_tools(self, messages, tools=None, project_root=None, **_):
        from app.mcp.tools.ledger_tools import LedgerRecordTool
        type(self).loop_thread = threading.get_ident()
        out = await LedgerRecordTool().execute(
            _workspace_path=project_root,
            observation={"source": "file", "result_path": "r.csv"},
            claim={"key": CLAIM, "value": 1},
        )
        assert not out.get("error"), out
        yield {"type": "text",
               "content": "done <self_assessment objective_met=\"true\" rationale=\"ok\"/>"}


def _run(proj, beside=None):
    """Run one Task block; ``beside`` is a coroutine function started on the
    same loop first (a stand-in for everything else the loop serves)."""
    block = Block(block_type="task", id="t1", name="T", instructions="record it")

    async def main():
        other = asyncio.ensure_future(beside()) if beside else None
        try:
            return await execute_block(block, ExecutionContext(run_id="run-1",
                                                               project_root=str(proj)))
        finally:
            if other is not None:
                other.cancel()

    with patch("app.streaming_tool_executor.StreamingToolExecutor", _RecordsOneClaim), \
         patch("app.agents.models.ModelManager.get_state",
               return_value={"aws_region": "us-east-1", "aws_profile": "x", "current_model": "f"}), \
         patch("app.mcp.enhanced_tools.create_secure_mcp_tools", return_value=[]):
        return asyncio.run(main())


def _ledger_part(artifact):
    parts = [o for o in artifact.outputs
             if (o.data or {}).get("ledger_claims") is not None]
    return parts[0].data["ledger_claims"] if parts else None


def test_the_listing_runs_on_another_thread_and_reaches_the_artifact(proj, monkeypatch):
    ran_on, real = [], svc.claims_recorded

    def recording(*a, **k):
        ran_on.append(threading.get_ident())
        return real(*a, **k)

    monkeypatch.setattr(svc, "claims_recorded", recording)
    artifact = _run(proj)
    assert len(ran_on) == 1                                   # the path ran
    assert ran_on[0] != _RecordsOneClaim.loop_thread          # the loop's, without the fix
    # And its result still reaches the outermost surface.
    assert _ledger_part(artifact) == [f"{CLAIM}@v1"]
    assert not artifact.failed


def test_the_loop_serves_other_work_while_a_slow_listing_runs(proj, monkeypatch):
    real, window, ticks = svc.claims_recorded, [], []

    def slow(*a, **k):
        window.append(time.monotonic())
        time.sleep(0.4)                                       # a large, cold ledger
        try:
            return real(*a, **k)
        finally:
            window.append(time.monotonic())

    async def ticker():
        while True:
            ticks.append(time.monotonic())
            await asyncio.sleep(0.01)

    monkeypatch.setattr(svc, "claims_recorded", slow)
    artifact = _run(proj, beside=ticker)
    assert len(window) == 2 and _ledger_part(artifact) == [f"{CLAIM}@v1"]
    during = [t for t in ticks if window[0] < t < window[1]]
    # 0.4 s of 10 ms ticks.  None without the fix: the loop was in the listing.
    assert len(during) >= 10, len(during)


def test_a_listing_that_fails_does_not_fail_the_task(proj, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("ledger unreadable")

    monkeypatch.setattr(svc, "claims_recorded", broken)
    artifact = _run(proj)
    assert not artifact.failed
    assert _ledger_part(artifact) is None
    # The claim itself was recorded; only the listing was lost.
    assert st.ledger_for(str(proj)).claim(CLAIM) is not None
