"""Ninth/tenth stall reports of 2026-12-06 (post15 build).

A: the loop was in _build_conversation_from_messages -> sanitize_message_content
   -> redact_garbled, about 116 ms of Python per MB of history, every turn.
B: the loop was in tick_system_jobs -> _memory_organize_gate ->
   get_review_summary, validating every memory twice.
"""
import asyncio
import inspect
import threading

import pytest

import app.agents.system_jobs as sj
from app import streaming_tool_executor as ste
from tests.turn_loop_source import run_turn_source


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(sj, "get_ziya_home", lambda: tmp_path)
    sj._reset_for_tests()
    yield tmp_path
    sj._reset_for_tests()


def _job(gate):
    async def run():
        return None
    return sj.SystemJob(name="probe", interval_s=60, gate=gate, run=run)


def test_a_system_job_gate_runs_off_the_event_loop(home):
    seen = []
    sj.register_system_job(_job(lambda: seen.append(threading.current_thread()) or True))

    async def main():
        return await sj.tick_system_jobs(now_ms=1_000_000), threading.current_thread()

    ran, loop_thread = asyncio.run(main())
    assert ran == ["probe"]                              # control: the gate's True still fires it
    assert seen and seen[0] is not loop_thread


def test_a_declining_gate_still_declines(home):
    sj.register_system_job(_job(lambda: False))
    assert asyncio.run(sj.tick_system_jobs(now_ms=1_000_000)) == []


def test_the_conversation_is_built_on_the_turn_pool():
    src = run_turn_source()
    assert "await run_on_turn_executor(\n        executor._build_conversation_from_messages, messages)" in src
    assert "= executor._build_conversation_from_messages(messages)" not in src
