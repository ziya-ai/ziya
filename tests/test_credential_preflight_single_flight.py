"""Concurrent callers of the credential preflight share one check.

Stall report of 2026-12-18 (15:44): seven threads were each inside
``check_endpoint -> _bedrock_check`` at once, building a boto3 client and
making an STS call, while the event loop waited for the GIL.  The lanes of a
fan-out start together and all miss the cache; the cache only helped the
lanes that started after the first check had finished.
"""
import threading
import time

import pytest

from app.utils import credential_preflight as cp


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    monkeypatch.delenv(cp.SKIP_ENV, raising=False)
    cp.invalidate()
    yield
    cp.invalidate()


def _slow_check(calls, verdict=(True, "ok"), hold=0.2):
    def check(endpoint):
        calls.append(endpoint)
        time.sleep(hold)
        return verdict
    return check


def _run_together(n, **kwargs):
    results = [None] * n
    gate = threading.Barrier(n)

    def lane(i):
        gate.wait(5)
        results[i] = cp.check_endpoint("bedrock", **kwargs)

    threads = [threading.Thread(target=lane, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    return results


def test_lanes_that_start_together_make_one_check(monkeypatch):
    calls = []
    monkeypatch.setattr(cp, "_check_uncached", _slow_check(calls))
    results = _run_together(7)
    assert results == [(True, "ok")] * 7          # every lane got the verdict
    assert calls == ["bedrock"]                   # from one check


def test_a_failed_verdict_is_shared_too(monkeypatch):
    calls = []
    monkeypatch.setattr(cp, "_check_uncached", _slow_check(calls, (False, "expired")))
    assert _run_together(4) == [(False, "expired")] * 4
    assert len(calls) == 1


def test_forced_checks_in_flight_together_also_share(monkeypatch):
    calls = []
    monkeypatch.setattr(cp, "_check_uncached", _slow_check(calls))
    assert _run_together(5, force=True) == [(True, "ok")] * 5
    assert len(calls) == 1


def test_a_later_forced_check_runs_again(monkeypatch):
    """Sharing is for checks in flight together, not a longer cache."""
    calls = []
    monkeypatch.setattr(cp, "_check_uncached", _slow_check(calls, hold=0))
    cp.check_endpoint("bedrock")
    cp.check_endpoint("bedrock")                  # cached
    assert len(calls) == 1
    cp.check_endpoint("bedrock", force=True)
    assert len(calls) == 2
    cp.invalidate("bedrock")
    cp.check_endpoint("bedrock")
    assert len(calls) == 3


def test_endpoints_do_not_wait_for_each_other(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    def check(endpoint):
        if endpoint == "bedrock":
            started.set()
            release.wait(5)
        return True, endpoint

    monkeypatch.setattr(cp, "_check_uncached", check)
    slow = threading.Thread(target=cp.check_endpoint, args=("bedrock",))
    slow.start()
    assert started.wait(5)
    t0 = time.monotonic()
    assert cp.check_endpoint("openai") == (True, "openai")
    assert time.monotonic() - t0 < 1
    release.set()
    slow.join(5)
