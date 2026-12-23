"""Concurrent cache misses for one configuration build one Bedrock client.

Stall report of 2026-12-21 (host greenmamba): "default executor did not
start a job for 3s".  21 default-executor workers were inside
``StreamingToolExecutor.__init__`` -> ``get_persistent_bedrock_client``, each
building its own boto3 session, STS client and bedrock-runtime client
(botocore ``list_available_services`` listing its data directory), and the
log then showed five ``Authenticated as`` lines in a row.  Task Card tasks
and delegates construct their executors with ``asyncio.to_thread``, so a
fan-out that starts on a configuration not yet cached sent every task into
the cache miss at once, and the cache had no single flight: each caller
built a client, the last one stored won, and the rest were thrown away.

What must hold:
  * N simultaneous misses for one configuration make one session, one STS
    call and one client, and every caller gets that client;
  * a build that fails is reported to the callers that waited on it, not
    retried by each of them in turn (a network outage would otherwise cost
    each waiter its own STS timeouts, one after another);
  * a call that arrives after a failure tries again.
"""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from app.providers import bedrock_client_cache as bcc

N = 12


@pytest.fixture(autouse=True)
def _clean_cache():
    bcc.clear_cache()
    yield
    bcc.clear_cache()


def _session_factory(counter, identity_result):
    """A create_fresh_boto3_session stand-in.  The STS call takes 200 ms so
    every caller arrives while the first build is still in flight."""
    def make(profile_name=None, **_kw):
        counter["sessions"] += 1
        session = MagicMock(name="session")
        sts = MagicMock(name="sts")

        def identity():
            counter["sts"] += 1
            time.sleep(0.2)
            return identity_result()
        sts.get_caller_identity.side_effect = identity
        runtime = MagicMock(name="runtime")
        session.client.side_effect = lambda service, **kw: sts if service == "sts" else runtime
        return session
    return make


def _call_concurrently(n, make_session):
    barrier = threading.Barrier(n)
    results = [None] * n

    def call(i):
        barrier.wait()
        try:
            results[i] = bcc.get_persistent_bedrock_client("p", "us-west-2", "model-herd", {})
        except Exception as e:  # noqa: BLE001 -- recorded for the assertions
            results[i] = e

    with patch("app.utils.aws_utils.create_fresh_boto3_session", side_effect=make_session), \
         patch("app.utils.custom_bedrock.CustomBedrockClient",
               side_effect=lambda c, model_config=None: c), \
         patch("app.utils.aws_utils.ThrottleSafeBedrock", side_effect=lambda c: c):
        threads = [threading.Thread(target=call, args=(i,)) for i in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        assert not any(t.is_alive() for t in threads), "a caller never returned"
    return results


def _expired():
    from botocore.exceptions import ClientError
    raise ClientError({"Error": {"Code": "ExpiredToken", "Message": "expired"}},
                      "GetCallerIdentity")


def test_concurrent_misses_build_one_client():
    counter = {"sessions": 0, "sts": 0}
    results = _call_concurrently(N, _session_factory(counter, lambda: {"Arn": "arn:test"}))
    errors = [r for r in results if isinstance(r, Exception)]
    assert errors == []
    assert counter == {"sessions": 1, "sts": 1}, (
        f"{counter['sessions']} sessions and {counter['sts']} STS calls for one "
        f"configuration requested by {N} callers at once")
    assert len({id(r) for r in results}) == 1, "callers got different clients"
    # And it is the cached one, which a later caller reuses without a build.
    assert bcc._client_cache[bcc.get_client_config_hash("p", "us-west-2", "model-herd")] is results[0]


def test_a_failed_build_is_shared_by_its_waiters():
    from app.utils.custom_exceptions import KnownCredentialException
    counter = {"sessions": 0, "sts": 0}
    results = _call_concurrently(N, _session_factory(counter, _expired))
    assert all(isinstance(r, KnownCredentialException) for r in results), results
    assert counter["sts"] == 1, (
        f"{counter['sts']} STS calls: each waiter retried the failed build itself")
    assert bcc._client_cache == {}


def test_a_call_after_a_failure_tries_again():
    from app.utils.custom_exceptions import KnownCredentialException
    counter = {"sessions": 0, "sts": 0}
    results = _call_concurrently(2, _session_factory(counter, _expired))
    assert all(isinstance(r, KnownCredentialException) for r in results)
    assert counter["sts"] == 1
    # The credentials are fixed; the next request builds and succeeds.
    results = _call_concurrently(1, _session_factory(counter, lambda: {"Arn": "arn:test"}))
    assert not isinstance(results[0], Exception), results[0]
    assert counter["sts"] == 2


def test_the_shared_client_keeps_a_connection_for_every_stream_worker():
    """Every task streams through the one cached client.  With a pool of 25,
    each stream beyond the 25th opened a TLS connection and dropped it
    afterwards (urllib3 does not block; it discards).  The pool must hold as
    many connections as the bedrock-io pool has workers."""
    from app.providers import bedrock as provider
    seen = {}

    def make(profile_name=None, **_kw):
        session = MagicMock()
        sts = MagicMock()
        sts.get_caller_identity.return_value = {"Arn": "arn:test"}

        def client(service, **kw):
            if service == "sts":
                return sts
            seen["config"] = kw.get("config")
            return MagicMock()
        session.client.side_effect = client
        return session

    with patch("app.utils.aws_utils.create_fresh_boto3_session", side_effect=make), \
         patch("app.utils.custom_bedrock.CustomBedrockClient",
               side_effect=lambda c, model_config=None: c), \
         patch("app.utils.aws_utils.ThrottleSafeBedrock", side_effect=lambda c: c):
        bcc.get_persistent_bedrock_client("p", "us-west-2", "model-pool", {})
    assert seen["config"] is not None, "no bedrock-runtime client was built"
    assert seen["config"].max_pool_connections >= provider._BEDROCK_POOL_SIZE, (
        f"the client keeps {seen['config'].max_pool_connections} connections for "
        f"{provider._BEDROCK_POOL_SIZE} stream workers")


def test_different_configurations_do_not_wait_for_each_other():
    """The lock is per configuration: a slow build for one model does not
    hold up the first build of another."""
    counter = {"sessions": 0, "sts": 0}
    started = threading.Event()
    release = threading.Event()

    def make(profile_name=None, **_kw):
        counter["sessions"] += 1
        session = MagicMock()
        sts = MagicMock()
        first = counter["sessions"] == 1

        def identity():
            if first:
                started.set()
                release.wait(10)
            return {"Arn": "arn:test"}
        sts.get_caller_identity.side_effect = identity
        session.client.side_effect = lambda service, **kw: sts if service == "sts" else MagicMock()
        return session

    with patch("app.utils.aws_utils.create_fresh_boto3_session", side_effect=make), \
         patch("app.utils.custom_bedrock.CustomBedrockClient",
               side_effect=lambda c, model_config=None: c), \
         patch("app.utils.aws_utils.ThrottleSafeBedrock", side_effect=lambda c: c):
        slow = threading.Thread(target=bcc.get_persistent_bedrock_client,
                                args=("p", "us-west-2", "model-a", {}))
        slow.start()
        assert started.wait(5)
        t0 = time.monotonic()
        other = bcc.get_persistent_bedrock_client("p", "us-west-2", "model-b", {})
        took = time.monotonic() - t0
        release.set()
        slow.join(10)
    assert other is not None
    assert took < 2, f"model-b's build waited {took:.1f}s on model-a's"
