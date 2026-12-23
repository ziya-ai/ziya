"""Streams that time out together share one credential probe.

Stall reports of 2026-12-20 (pid 42700, twelve of thirteen in ten hours):
every one of the loop's 22 default-executor workers was inside
``credential_failure -> _bedrock_check -> provider.check_credentials``, each
building its own boto3 session, running its own credential process and
making its own STS call.  A 71-lane fan-out lost the network; each lane's
stream hit a read timeout and asked, through ``asyncio.to_thread``, whether
the credential had expired.  Nothing else given to ``to_thread`` could
start, and the event loop waited for the GIL behind the probes.

``check_endpoint`` had been made single-flight on 2026-12-18;
``credential_failure`` had not, and both parked their waiters on
default-executor threads.

Seams, in order: the provider's ``check_credentials`` is what is counted;
``credential_failure_async`` is what shares it; the streaming executor's two
callers (``_credential_failure_behind_timeout``, ``_hold_for_credentials``)
are what must reach it.  The last two tests fail until the executor diff is
applied.
"""
import asyncio
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_await_diff_apply as h  # noqa: E402

from app.utils import credential_preflight as cp  # noqa: E402

HELP = "Your Midway session has expired.\nRun mwinit -o and try again."
LANES = 30


class _Prov:
    """An auth provider whose check takes a while, as an STS call does."""

    def __init__(self, ok, msg, hold=0.2):
        self.ok, self.msg, self.hold = ok, msg, hold
        self.calls = 0
        self.threads = []
        self._lock = threading.Lock()

    def check_credentials(self, profile_name=None, region=None):
        with self._lock:
            self.calls += 1
            self.threads.append(threading.current_thread().name)
        time.sleep(self.hold)
        return self.ok, self.msg

    def get_credential_help_message(self, ctx=None):
        return HELP


class _CountingPool(ThreadPoolExecutor):
    """Stands in for the loop's default executor and counts what it is given."""

    def __init__(self):
        super().__init__(max_workers=4, thread_name_prefix="default-exec")
        self.jobs = 0

    def submit(self, fn, /, *args, **kwargs):
        self.jobs += 1
        return super().submit(fn, *args, **kwargs)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    cp.reset_for_tests()
    monkeypatch.delenv(cp.SKIP_ENV, raising=False)
    yield
    cp.reset_for_tests()


@pytest.fixture
async def default_pool():
    pool = _CountingPool()
    asyncio.get_running_loop().set_default_executor(pool)
    yield pool
    pool.shutdown(wait=False)


def _provider(monkeypatch, ok, msg, hold=0.2):
    prov = _Prov(ok, msg, hold)
    monkeypatch.setattr("app.plugins.get_active_auth_provider", lambda: prov)
    return prov


# ── credential_failure_async ──────────────────────────────────────────────

async def test_streams_that_ask_together_make_one_probe_off_the_default_executor(
        monkeypatch, default_pool):
    prov = _provider(monkeypatch, True, "Authenticated as arn:aws:sts::1:assumed-role/x")
    answers = await asyncio.gather(*(cp.credential_failure_async("bedrock") for _ in range(LANES)))
    assert answers == [None] * LANES                 # every lane got the verdict
    assert prov.calls == 1                           # from one probe
    assert prov.threads[0].startswith("ziya-cred-check")
    assert default_pool.jobs == 0                    # no to_thread worker was taken


async def test_an_expired_credential_reaches_every_stream_from_one_probe(monkeypatch):
    prov = _provider(monkeypatch, False, "Midway credentials have expired")
    answers = await asyncio.gather(*(cp.credential_failure_async("bedrock") for _ in range(LANES)))
    assert answers == [HELP] * LANES
    assert prov.calls == 1
    # The launch preflight learns it too, without another check.
    assert cp.check_endpoint("bedrock") == (False, HELP)
    assert prov.calls == 1


async def test_a_probe_that_hit_the_network_is_shared_and_is_not_a_bad_credential(monkeypatch):
    """The case in the reports: the probe itself could not connect."""
    prov = _provider(monkeypatch, False,
                     "Authentication failed: Could not connect to the endpoint URL: https://sts")
    answers = await asyncio.gather(*(cp.credential_failure_async("bedrock") for _ in range(LANES)))
    assert answers == [None] * LANES
    assert prov.calls == 1


async def test_sharing_is_for_probes_in_flight_not_a_cache(monkeypatch):
    prov = _provider(monkeypatch, True, "ok", hold=0)
    assert await cp.credential_failure_async("bedrock") is None
    assert await cp.credential_failure_async("bedrock") is None
    assert prov.calls == 2
    # A credential that expires between two questions is seen by the second.
    prov.ok, prov.msg = False, "Midway credentials have expired"
    assert await cp.credential_failure_async("bedrock") == HELP
    assert prov.calls == 3


async def test_a_cancelled_stream_does_not_take_the_probe_from_the_others(monkeypatch):
    prov = _provider(monkeypatch, False, "Midway credentials have expired")
    first = asyncio.ensure_future(cp.credential_failure_async("bedrock"))
    rest = [asyncio.ensure_future(cp.credential_failure_async("bedrock")) for _ in range(5)]
    await asyncio.sleep(0.05)                        # the probe is out
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert await asyncio.gather(*rest) == [HELP] * 5
    assert prov.calls == 1


async def test_endpoints_with_no_check_answer_none(monkeypatch, default_pool):
    prov = _provider(monkeypatch, False, "expired")
    assert await cp.credential_failure_async(None) is None
    assert await cp.credential_failure_async("local") is None
    monkeypatch.setenv(cp.SKIP_ENV, "1")
    assert await cp.credential_failure_async("bedrock") is None
    assert prov.calls == 0 and default_pool.jobs == 0


async def test_the_async_form_asks_whatever_credential_failure_is(monkeypatch):
    """The executor's tests replace ``cp.credential_failure``; the async form
    must reach the replacement, also when the suite's ``SKIP_ENV`` is set
    (tests/conftest.py sets it for every test)."""
    monkeypatch.setenv(cp.SKIP_ENV, "1")
    asked = []
    monkeypatch.setattr(cp, "credential_failure", lambda ep: asked.append(ep) or HELP)
    assert await cp.credential_failure_async("bedrock") == HELP
    assert asked == ["bedrock"]


async def test_a_probe_that_raises_reaches_the_caller_and_the_next_one_runs(monkeypatch):
    def boom(endpoint):
        raise RuntimeError("no plugins")
    monkeypatch.setattr(cp, "credential_failure", boom)
    with pytest.raises(RuntimeError):
        await cp.credential_failure_async("bedrock")
    monkeypatch.setattr(cp, "credential_failure", lambda endpoint: HELP)
    assert await cp.credential_failure_async("bedrock") == HELP


# ── the launch preflight shares the same way ──────────────────────────────

async def test_fanout_lanes_checking_together_take_no_default_executor_worker(
        monkeypatch, default_pool):
    prov = _provider(monkeypatch, True, "ok")
    results = await asyncio.gather(*(cp.check_endpoint_async("bedrock") for _ in range(LANES)))
    assert results == [(True, "ok")] * LANES
    assert prov.calls == 1
    assert default_pool.jobs == 0


async def test_a_forced_check_shares_one_in_flight_and_runs_again_afterwards(monkeypatch):
    prov = _provider(monkeypatch, True, "ok")
    plain = asyncio.ensure_future(cp.check_endpoint_async("bedrock"))
    await asyncio.sleep(0.05)
    forced = asyncio.ensure_future(cp.check_endpoint_async("bedrock", force=True))
    assert await plain == (True, "ok") and await forced == (True, "ok")
    assert prov.calls == 1                           # it waited for the check that was out
    assert await cp.check_endpoint_async("bedrock") == (True, "ok")
    assert prov.calls == 1                           # cached
    assert await cp.check_endpoint_async("bedrock", force=True) == (True, "ok")
    assert prov.calls == 2                           # forced, nothing in flight: a new check


# ── threads calling the blocking form ─────────────────────────────────────

def test_threads_that_probe_together_share_one_probe(monkeypatch):
    prov = _provider(monkeypatch, False, "Midway credentials have expired")
    n = 7
    results = [None] * n
    gate = threading.Barrier(n)

    def lane(i):
        gate.wait(5)
        results[i] = cp.credential_failure("bedrock")

    threads = [threading.Thread(target=lane, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results == [HELP] * n
    assert prov.calls == 1
    # Not a cache: the next call probes again.
    assert cp.credential_failure("bedrock") == HELP
    assert prov.calls == 2


# ── through the streaming executor (needs the executor diff) ──────────────

def _executors(n):
    out = []
    for _ in range(n):
        ex = h._make_executor(h._Provider([]))
        ex.endpoint = "bedrock"
        ex._background_turn = False
        out.append(ex)
    return out


async def test_timeouts_in_many_streams_cost_one_probe_and_no_default_worker(
        monkeypatch, default_pool):
    prov = _provider(monkeypatch, False, "Midway credentials have expired")
    answers = await asyncio.gather(*(
        ex._credential_failure_behind_timeout(4) for ex in _executors(LANES)))
    assert answers == [HELP] * LANES
    assert prov.calls == 1, f"{prov.calls} probes for {LANES} streams that timed out together"
    assert default_pool.jobs == 0, "the probe went through the loop's default executor"


async def test_turns_waiting_for_credentials_share_their_first_check(monkeypatch, default_pool):
    from app.streaming_tool_executor import StreamingToolExecutor
    decision = StreamingToolExecutor._AUTH_WAIT_DECISION
    # Valid: each wait asks once and answers "do not wait".
    prov = _provider(monkeypatch, True, "ok")

    async def hold(ex):
        return [ev async for ev in ex._hold_for_credentials(7, {}, lambda: False)]

    outcomes = await asyncio.gather(*(hold(ex) for ex in _executors(10)))
    assert outcomes == [[{"type": decision, "resume": False}]] * 10
    assert prov.calls == 1
    assert default_pool.jobs == 0
