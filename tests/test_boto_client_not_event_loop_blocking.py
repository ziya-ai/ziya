"""boto3 client construction must not run on the event loop.

The stall watchdog caught the loop twice on 2026-10-10, both times inside
``botocore.loaders.list_available_services`` (an ``os.path.isdir`` /
``isfile`` scan of the data directories) reached from ``session.client``:

  * ``app/api/task_cards.py`` ``_run`` -> ``check_aws_credentials`` (launch
    preflight; also an STS round trip, ~10 s cold);
  * ``app/services/model_resolver.py`` ``_call_bedrock`` -> ``boto3.Session``
    + ``session.client`` (memory triage, extraction, every service call).

Only the ``converse`` call itself used to go through ``asyncio.to_thread``.
"""
import ast
import asyncio
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

import pytest


@pytest.fixture(autouse=True)
def _fresh_service_clients():
    from app.services import model_resolver as mr
    clear = getattr(mr, "clear_service_client_cache", lambda: None)
    clear()
    yield
    clear()


def test_call_bedrock_builds_session_and_client_off_the_loop(monkeypatch):
    import boto3
    from app.services import model_resolver as mr
    from app.utils import service_tier as st

    seen = {}

    class _Client:
        def converse(self, **kw):
            seen["converse"] = threading.current_thread()
            return {"output": {"message": {"content": [{"text": "ok"}]}}}

    class _Session:
        def __init__(self, *a, **kw):
            seen["session"] = threading.current_thread()

        def client(self, *a, **kw):
            seen["client"] = threading.current_thread()
            return _Client()

    monkeypatch.setattr(boto3, "Session", _Session)
    monkeypatch.setattr(st, "converse_kwargs", lambda _mid: {})
    loop = asyncio.new_event_loop()
    try:
        out = loop.run_until_complete(mr._call_bedrock(
            {"model_id": "m", "region": "us-east-1"}, "s", "u", 10, 0.2))
    finally:
        loop.close()
    assert out == "ok"
    assert set(seen) == {"session", "client", "converse"}, seen
    for k, t in seen.items():
        assert t is not threading.main_thread(), f"{k} ran on the event loop"


# ── service-client cache: keyed per (profile, region), refreshed on auth ────

class _ExpiredTokenException(Exception):
    pass


_ExpiredTokenException.__name__ = "ExpiredTokenException"


def _install_fake_boto(monkeypatch, fail_first_n=0, error=None):
    """Fake boto3.Session; records each construction's (profile, region)."""
    import boto3
    from app.utils import service_tier as st
    made = []
    state = {"fails": fail_first_n}

    class _Client:
        def __init__(self, tag):
            self.tag = tag

        def converse(self, **kw):
            if state["fails"] > 0:
                state["fails"] -= 1
                raise error
            return {"output": {"message": {"content": [{"text": f"ok:{self.tag}"}]}}}

    class _Session:
        def __init__(self, profile_name=None, **kw):
            self.profile = profile_name

        def client(self, service, region_name=None, **kw):
            made.append((self.profile, region_name))
            return _Client(len(made))

    monkeypatch.setattr(boto3, "Session", _Session)
    monkeypatch.setattr(st, "converse_kwargs", lambda _mid: {})
    return made


def _call(region="us-east-1", model="m"):
    from app.services import model_resolver as mr
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(mr._call_bedrock(
            {"model_id": model, "region": region}, "s", "u", 10, 0.2))
    finally:
        loop.close()


def test_same_profile_and_region_reuse_one_client_across_models(monkeypatch):
    monkeypatch.setenv("ZIYA_AWS_PROFILE", "p1")
    made = _install_fake_boto(monkeypatch)
    assert _call(model="a") == "ok:1"
    assert _call(model="b") == "ok:1"
    assert made == [("p1", "us-east-1")]


def test_different_region_or_profile_gets_its_own_client(monkeypatch):
    monkeypatch.setenv("ZIYA_AWS_PROFILE", "p1")
    made = _install_fake_boto(monkeypatch)
    _call(region="us-east-1")
    _call(region="us-west-2")
    monkeypatch.setenv("ZIYA_AWS_PROFILE", "p2")
    _call(region="us-east-1")
    assert made == [("p1", "us-east-1"), ("p1", "us-west-2"), ("p2", "us-east-1")]


def test_concurrent_calls_build_one_client(monkeypatch):
    from app.services import model_resolver as mr
    monkeypatch.setenv("ZIYA_AWS_PROFILE", "p1")
    made = _install_fake_boto(monkeypatch)

    async def many():
        return await asyncio.gather(*[
            mr._call_bedrock({"model_id": f"m{i}", "region": "us-east-1"}, "s", "u", 10, 0.2)
            for i in range(8)])

    loop = asyncio.new_event_loop()
    try:
        out = loop.run_until_complete(many())
    finally:
        loop.close()
    assert out == ["ok:1"] * 8
    assert made == [("p1", "us-east-1")]


def test_auth_failure_rebuilds_the_client_once_and_succeeds(monkeypatch):
    """A refreshed ~/.aws/credentials must be picked up: the cached client
    is dropped and rebuilt from a fresh Session."""
    monkeypatch.setenv("ZIYA_AWS_PROFILE", "p1")
    err = _ExpiredTokenException("The security token included in the request is expired")
    made = _install_fake_boto(monkeypatch, fail_first_n=1, error=err)
    assert _call() == "ok:2"
    assert made == [("p1", "us-east-1"), ("p1", "us-east-1")]
    # The rebuilt client is what is cached now.
    assert _call() == "ok:2" and len(made) == 2


def test_non_auth_failure_does_not_rebuild(monkeypatch):
    monkeypatch.setenv("ZIYA_AWS_PROFILE", "p1")
    made = _install_fake_boto(monkeypatch, fail_first_n=1,
                              error=ValueError("ValidationException: bad input"))
    with pytest.raises(ValueError):
        _call()
    assert made == [("p1", "us-east-1")]


def test_launch_preflight_offloads_check_aws_credentials():
    """The launch preflight moved out of ``app/api/task_cards.py`` ``_run``
    into ``app/agents/run_driver.py`` ``_preflight``, which every launch path
    shares, and the check itself into ``app/utils/credential_preflight``.
    ``_preflight`` must reach the blocking check only through the awaited
    ``check_endpoint_async``; nothing that builds a client or calls STS may
    be called inline."""
    blocking = {"check_aws_credentials", "check_endpoint", "_check_uncached", "_bedrock_check"}
    tree = ast.parse((ROOT / "app/agents/run_driver.py").read_text())
    fns = [n for n in ast.walk(tree)
           if isinstance(n, ast.AsyncFunctionDef) and n.name == "_preflight"]
    assert fns, "async _preflight not found in app/agents/run_driver.py -- renamed?"
    inline, awaited = [], []
    for fn in fns:
        for node in ast.walk(fn):
            if isinstance(node, ast.Await) and isinstance(node.value, ast.Call):
                f = node.value.func
                if (f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)) \
                        == "check_endpoint_async":
                    awaited.append(node.lineno)
            if isinstance(node, ast.Call):
                f = node.func
                name = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                if name in blocking:
                    inline.append((name, node.lineno))
    assert not inline, f"blocking credential check called on the event loop: {inline}"
    assert awaited, "launch preflight no longer checks credentials at all"

    # The launch path of the task-card API goes through that driver.
    api = (ROOT / "app/api/task_cards.py").read_text()
    assert "start_run(" in api and not blocking & {
        (n.func.attr if isinstance(n.func, ast.Attribute) else getattr(n.func, "id", None))
        for n in ast.walk(ast.parse(api)) if isinstance(n, ast.Call)}


def test_check_endpoint_async_runs_the_check_off_the_event_loop(monkeypatch):
    """What ``_preflight`` awaits: a forced check (the launch's) runs
    ``check_endpoint`` on the credential-check pool, never on the loop's
    thread and never on the default executor."""
    from app.utils import credential_preflight as cp
    cp.reset_for_tests()
    monkeypatch.delenv(cp.SKIP_ENV, raising=False)
    seen = {}

    def fake_check(endpoint=None, *, ttl_s=cp.TTL_SECS, force=False):
        seen.update(thread=threading.current_thread(), endpoint=endpoint, force=force)
        return True, "ok"

    monkeypatch.setattr(cp, "check_endpoint", fake_check)
    monkeypatch.setattr(asyncio, "to_thread", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("the default executor must not be used for a credential check")))

    async def go():
        loop_thread = threading.current_thread()
        out = await cp.check_endpoint_async("bedrock", force=True)
        return loop_thread, out

    try:
        loop_thread, out = asyncio.run(go())
    finally:
        cp.reset_for_tests()
    assert out == (True, "ok")
    assert seen["endpoint"] == "bedrock" and seen["force"] is True
    assert seen["thread"] is not loop_thread
    assert seen["thread"].name.startswith("ziya-cred-check")
