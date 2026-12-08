"""Job tool -> real journal matcher: pending waits cannot occupy the default pool."""
import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from app.jobs import manager
from app.mcp.tools import job_tools
from app.utils import tool_interrupt


@pytest.fixture
def waiting_job(tmp_path, monkeypatch):
    journal = tmp_path / 'journal.jsonl'
    journal.write_text(json.dumps({'t': 'output', 'seq': 1, 'cmd_seq': 1,
                                   'text': 'begin\n'}) + '\n')
    state = {'state': 'running'}
    job = SimpleNamespace(journal_path=journal, state=lambda: dict(state), meta={})
    mgr = manager.JobManager()
    monkeypatch.setattr(mgr, 'get', lambda *a, **k: job)
    monkeypatch.setattr(mgr, 'start', lambda *a, **k: {'job_id': 'job_test'})
    monkeypatch.setattr(mgr, '_record_exit', lambda *a: 'obs_test')
    monkeypatch.setattr(manager, 'get_job_manager', lambda: mgr)
    monkeypatch.setattr(job_tools, '_get_project_root', lambda kw: str(tmp_path))
    monkeypatch.setattr(job_tools, '_owner', lambda kw: {})
    monkeypatch.setattr(job_tools, '_task_scope', lambda: None)
    entered = []
    finished = []
    real_wait = mgr.wait

    def observed(*args, **kwargs):
        entered.append(threading.current_thread().name)
        try:
            return real_wait(*args, **kwargs)
        finally:
            finished.append(True)

    monkeypatch.setattr(mgr, 'wait', observed)
    return mgr, journal, state, entered, finished


async def eventually(predicate):
    async def poll():
        while not predicate():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(poll(), 2)


def call_tool(inline, timeout=30, **kwargs):
    if inline:
        return job_tools.JobStartTool().execute(command='unused', wait_s=timeout, **kwargs)
    return job_tools.JobWaitTool().execute(job_id='job_test', timeout_s=timeout, **kwargs)


@pytest.mark.parametrize('inline', [False, True], ids=['job_wait', 'job_start_wait'])
async def test_pending_waits_leave_default_pool_available(waiting_job, inline):
    _, _, _, entered, finished = waiting_job
    pool = ThreadPoolExecutor(max_workers=2)
    asyncio.get_running_loop().set_default_executor(pool)
    feedback, token = tool_interrupt.bind()
    tasks = [asyncio.create_task(call_tool(inline)) for _ in range(2)]
    try:
        await eventually(lambda: len(entered) == 2)
        assert not any(t.done() for t in tasks), 'positive control: both waits really pending'
        # Same executor used by interactive request handlers, with every
        # worker occupied by waits in the original implementation.
        assert await asyncio.wait_for(asyncio.to_thread(lambda: 'responsive'), 0.5) == 'responsive'
        feedback.set()
        results = await asyncio.wait_for(asyncio.gather(*tasks), 2)
        for result in results:
            assert result['reason'] == 'user_message'
            assert result['interrupted_by_user'] is True
            assert result['still_running'] is True
            assert result['next_seq'] == 2 and 'begin' in result['tail']
            assert 'from_seq=2' in result['next']
        assert len(finished) == 2
    finally:
        feedback.set()
        await asyncio.gather(*tasks, return_exceptions=True)
        tool_interrupt.reset(token)
        pool.shutdown(wait=True)


@pytest.mark.parametrize('inline', [False, True])
async def test_cancelled_await_releases_observer_not_job(waiting_job, inline):
    _, _, state, entered, finished = waiting_job
    feedback, token = tool_interrupt.bind()
    task = asyncio.create_task(call_tool(inline))
    try:
        await eventually(lambda: bool(entered))
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await eventually(lambda: bool(finished))
        assert state == {'state': 'running'}
    finally:
        feedback.set()  # also drains the original worker after regression failure
        await asyncio.gather(task, return_exceptions=True)
        await eventually(lambda: bool(finished))
        tool_interrupt.reset(token)


@pytest.mark.parametrize('inline', [False, True])
async def test_timeout_preserves_tail_cursor_and_checkpoint(waiting_job, inline):
    start = time.monotonic()
    result = await call_tool(inline, timeout=0.15)
    assert time.monotonic() - start >= 0.14
    assert result['reason'] == 'timeout' and result['timed_out'] is True
    assert result['still_running'] is True
    assert result['from_seq'] == 1 and result['next_seq'] == 2
    assert 'begin' in result['tail'] and 'from_seq=2' in result['next']


@pytest.mark.parametrize('until, extra, reason', [
    (['pattern'], {'pattern': 'begin'}, 'pattern'),
    (['lines'], {'lines': 1}, 'lines'),
    (['change'], {}, 'change'),
    (['quiet'], {'quiet_ms': 50}, 'quiet'),
])
async def test_conditions_still_use_real_matcher(waiting_job, until, extra, reason):
    result = await call_tool(False, until=until, **extra)
    assert result['reason'] == reason and result['next_seq'] == 2
    assert result['still_running'] is True and 'begin' in result['tail']


async def test_exit_and_lost_and_validation(waiting_job):
    _, journal, state, _, _ = waiting_job
    bad = await call_tool(False, until=['pattern'], pattern='')
    assert bad['ok'] is False and bad['error'] == 'bad_request'
    state.update(state='lost')
    lost = await call_tool(False)
    assert lost['reason'] == 'lost' and lost['still_running'] is False
    with journal.open('a') as f:
        f.write(json.dumps({'t': 'exit', 'seq': 2, 'cmd_seq': 1, 'code': 7}) + '\n')
    state.update(state='exited', exit_code=7)
    result = await call_tool(False, from_seq=2)
    assert result['reason'] == 'exit' and result['exit_code'] == 7
    assert result['obs_id'] == 'obs_test' and result['still_running'] is False
    assert result['from_seq'] == 2 and result['next_seq'] == 3
    assert 'begin' not in result['tail'] and 'exit 7' in result['tail']


async def test_queued_observer_cancelled_before_it_runs(waiting_job, monkeypatch):
    _, _, _, entered, _ = waiting_job
    pool = ThreadPoolExecutor(max_workers=1)
    monkeypatch.setattr(manager, '_WAIT_EXECUTOR', pool)
    release = threading.Event()
    occupied = threading.Event()

    def hold():
        occupied.set()
        release.wait(5)

    blocker = pool.submit(hold)
    await eventually(occupied.is_set)
    task = asyncio.create_task(call_tool(False))
    try:
        await asyncio.sleep(0.05)
        assert not entered and not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        release.set()
        # A barrier proves the queue drained, without sleeping for a guess.
        await asyncio.wrap_future(pool.submit(lambda: None))
        assert not entered
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        pool.shutdown(wait=True)
