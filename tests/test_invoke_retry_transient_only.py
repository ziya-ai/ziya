"""Provider-call retry loops retry transient failures only.

Found by the generalised ``retry_loop`` lint (app/utils/script_lint.py):

* ``RetryingChatBedrock.invoke`` (app/agents/agent.py) caught every
  exception and retried it 1 s / 2 s / 4 s; only throttling changed the
  backoff.  A ValidationException was sent four times before it was raised.
* ``judge_conversation`` (scripts/memory_quality_score.py) retried JSON
  parse errors, and could not retry an outage at all: ``call_service_model``
  raises ``ServiceInfraError``, a BaseException, past ``except Exception``.

Both now ask ``app.utils.infra_errors.retryable_kind``, which is
``infra_kind`` (the shared outage classifier) without the outages a retry
cannot fix, plus provider server errors.
"""
import asyncio
import json

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from app.utils import infra_errors as ie
from app.utils.infra_errors import ServiceInfraError, retryable_kind


def _client_error(code, status, message="m"):
    return ClientError({"Error": {"Code": code, "Message": message},
                        "ResponseMetadata": {"HTTPStatusCode": status}}, "Converse")


def _wrapped(inner):
    """What LangChain's ChatBedrock raises: a ValueError raised while handling
    the ClientError (so the ClientError is its __context__)."""
    try:
        raise inner
    except ClientError:
        try:
            raise ValueError(f"Error raised by bedrock service: {inner}")
        except ValueError as e:
            return e


# -- the classifier ----------------------------------------------------------

@pytest.mark.parametrize("exc", [
    _client_error("ValidationException", 400, "messages: text field is blank"),
    _client_error("ValidationException", 400, "Input is too long for requested model."),
    _client_error("AccessDeniedException", 403, "not authorized"),
    _client_error("ExpiredTokenException", 400, "The security token included in the request is expired"),
    _client_error("ResourceNotFoundException", 404),
    _wrapped(_client_error("ValidationException", 400, "bad")),
    ValueError("prompt is too long: 210000 tokens > 200000 maximum"),
    RuntimeError("boom"),
    KeyError("x"),
])
def test_permanent_failures_are_not_retryable(exc):
    assert retryable_kind(exc) == ""


@pytest.mark.parametrize("exc,kind", [
    (_client_error("ThrottlingException", 400, "Too many tokens, please wait"), "throttling"),
    (_client_error("TooManyRequestsException", 429), "throttling"),
    (_client_error("InternalServerException", 500), "transient_service_error"),
    (_client_error("ServiceUnavailableException", 503), "transient_service_error"),
    (_client_error("SomethingNew", 502), "transient_service_error"),
    (_wrapped(_client_error("ThrottlingException", 400)), "throttling"),
    (_wrapped(_client_error("InternalServerException", 500)), "transient_service_error"),
    (EndpointConnectionError(endpoint_url="https://bedrock.example"), "connection_error"),
    (TimeoutError("Read timed out"), "timeout"),
    (_client_error("InvalidSignatureException", 403,
                   "Signature expired: 20261215T000000Z is now earlier than ..."), "timeout"),
    (RuntimeError("An error occurred (internalServerException): The system encountered an "
                  "unexpected error"), "transient_service_error"),
])
def test_transient_failures_are_retryable(exc, kind):
    assert retryable_kind(exc) == kind
    assert kind in ie.RETRYABLE_KINDS


def test_an_outage_wrapper_keeps_the_kind_of_its_cause():
    assert retryable_kind(ServiceInfraError(_client_error("ThrottlingException", 400))) == "throttling"
    assert retryable_kind(ServiceInfraError(
        _client_error("ExpiredTokenException", 400, "expired token"))) == ""


# -- RetryingChatBedrock.invoke ------------------------------------------------

class _Model:
    """Raises the scripted errors in turn, then answers."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = 0

    def invoke(self, *a, **k):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return "answer"


@pytest.fixture
def sleeps(monkeypatch):
    import app.agents.agent as agent
    seen = []
    monkeypatch.setattr(agent.time, "sleep", lambda s: seen.append(s))
    return seen


def _invoke(model):
    from app.agents.agent import RetryingChatBedrock
    return RetryingChatBedrock(model).invoke("hello")


def test_invoke_raises_a_validation_error_at_once(sleeps):
    err = _client_error("ValidationException", 400, "messages: text field is blank")
    model = _Model(err, err, err, err)
    with pytest.raises(ClientError) as raised:
        _invoke(model)
    assert raised.value is err
    assert model.calls == 1 and sleeps == []


def test_invoke_raises_a_wrapped_access_denied_at_once(sleeps):
    model = _Model(*[_wrapped(_client_error("AccessDeniedException", 403))] * 4)
    with pytest.raises(ValueError):
        _invoke(model)
    assert model.calls == 1 and sleeps == []


def test_invoke_still_retries_throttling_with_its_backoff(sleeps):
    t = _client_error("ThrottlingException", 400, "Too many requests")
    model = _Model(t, t)
    assert _invoke(model) == "answer"
    assert model.calls == 3 and sleeps == [5.0, 10.0]


def test_invoke_retries_a_server_error_and_a_dropped_connection(sleeps):
    model = _Model(_client_error("InternalServerException", 500),
                   EndpointConnectionError(endpoint_url="https://bedrock.example"))
    assert _invoke(model) == "answer"
    assert model.calls == 3 and sleeps == [1.0, 2.0]


def test_invoke_gives_up_after_its_attempts(sleeps):
    t = _client_error("ThrottlingException", 400)
    model = _Model(*[t] * 10)
    with pytest.raises(ClientError):
        _invoke(model)
    assert model.calls == 4 and sleeps == [5.0, 10.0, 20.0]


# -- scripts/memory_quality_score.judge_conversation ---------------------------

GOOD = json.dumps({"coverage": [], "produced": []})


@pytest.fixture
def judge(monkeypatch):
    import app.services.model_resolver as mr
    from scripts import memory_quality_score as mqs
    state = {"calls": 0, "replies": []}

    async def fake_call(**kw):
        state["calls"] += 1
        r = state["replies"].pop(0)
        if isinstance(r, BaseException):
            raise r
        return r

    async def no_sleep(s):
        state.setdefault("sleeps", []).append(s)

    monkeypatch.setattr(mr, "call_service_model", fake_call)
    monkeypatch.setattr(mqs.asyncio, "sleep", no_sleep)

    def run(*replies):
        state["replies"] = list(replies)
        return asyncio.new_event_loop().run_until_complete(
            mqs.judge_conversation("transcript", [{"content": "a fact"}], []))
    return run, state


def test_judge_does_not_retry_unparseable_json(judge):
    run, state = judge
    with pytest.raises(RuntimeError, match="unparseable JSON"):
        run("not json", GOOD, GOOD)
    assert state["calls"] == 1


def test_judge_retries_a_transient_outage(judge):
    run, state = judge
    out = run(ServiceInfraError(_client_error("ThrottlingException", 400)), GOOD)
    assert isinstance(out, tuple) and out[1] == {}
    assert state["calls"] == 2 and state["sleeps"] == [1.0]


def test_judge_reraises_an_expired_credential_without_retrying(judge):
    run, state = judge
    err = ServiceInfraError(_client_error("ExpiredTokenException", 400, "expired token"))
    with pytest.raises(ServiceInfraError):
        run(err, GOOD)
    assert state["calls"] == 1


def test_judge_raises_a_permanent_model_error_at_once(judge):
    run, state = judge
    with pytest.raises(RuntimeError, match="ValidationException"):
        run(_client_error("ValidationException", 400), GOOD)
    assert state["calls"] == 1


# -- RetryingChatBedrock.astream ------------------------------------------------
# The LangChain stream path (reached only by an endpoint the provider factory
# cannot build; every configured endpoint streams directly).  Its first
# ``except Exception`` catches everything, so the throttling and "retrying in"
# branches below it never run: one model call per turn, whatever the error.
# Pinned so that reordering those handlers cannot start retrying a rejected
# request.

class _StreamModel:
    def __init__(self, *errors):
        self.errors = list(errors)
        self.calls = 0

    async def astream(self, *a, **k):
        from langchain_core.messages import AIMessageChunk
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        yield AIMessageChunk(content="ok")


def _astream(model, monkeypatch):
    import asyncio
    import app.agents.agent as agent
    from langchain_core.messages import HumanMessage
    slept = []

    async def no_sleep(s):
        slept.append(s)

    async def run():
        out = []
        async for chunk in agent.RetryingChatBedrock(model).astream([HumanMessage(content="hi")]):
            out.append(str(getattr(chunk, "content", chunk)))
        return out

    real = asyncio.sleep
    monkeypatch.setattr(agent.asyncio, "sleep", no_sleep)
    try:
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(run()), slept
        finally:
            loop.close()
    finally:
        monkeypatch.setattr(agent.asyncio, "sleep", real)


def test_astream_streams_a_clean_answer(monkeypatch):
    model = _StreamModel()
    out, slept = _astream(model, monkeypatch)
    assert out == ["ok"] and model.calls == 1 and slept == []


@pytest.mark.parametrize("error", [
    _client_error("ValidationException", 400),
    _client_error("AccessDeniedException", 403),
])
def test_astream_sends_a_rejected_request_once(monkeypatch, error):
    model = _StreamModel(error)
    with pytest.raises(type(error)):
        _astream(model, monkeypatch)
    assert model.calls == 1


def test_astream_reports_a_wrapped_error_as_a_chunk_without_a_second_call(monkeypatch):
    model = _StreamModel(ValueError("Error raised by bedrock service: ValidationException: bad"))
    out, slept = _astream(model, monkeypatch)
    assert model.calls == 1 and slept == []
    assert len(out) == 1 and '"error"' in out[0]


# -- RetryingChatBedrock.astream -----------------------------------------------
# Its first ``except Exception`` caught everything, so the throttling and
# retry branches after it never ran: a throttled request failed on its first
# try, and nothing was retried.

class _ScriptedStream:
    def __init__(self, *errors, fail_after_chunk=None):
        self.errors = list(errors)
        self.calls = 0
        self.fail_after_chunk = fail_after_chunk

    async def astream(self, *a, **k):
        from langchain_core.messages import AIMessageChunk
        self.calls += 1
        if self.fail_after_chunk is not None and self.calls == 1:
            yield AIMessageChunk(content="partial")
            raise self.fail_after_chunk
        if self.errors:
            raise self.errors.pop(0)
        yield AIMessageChunk(content="answer")


@pytest.fixture
def async_sleeps(monkeypatch):
    import app.agents.agent as agent
    seen = []

    async def fake(s):
        seen.append(s)
    monkeypatch.setattr(agent.asyncio, "sleep", fake)
    return seen


def _run_astream(model):
    import asyncio
    from langchain_core.messages import HumanMessage
    from app.agents.agent import RetryingChatBedrock

    async def go():
        out = []
        async for c in RetryingChatBedrock(model).astream([HumanMessage(content="hi")]):
            out.append(str(getattr(c, "content", c)))
        return out
    return asyncio.run(go())


def test_astream_retries_throttling_with_its_backoff(async_sleeps):
    m = _ScriptedStream(_client_error("ThrottlingException", 429), _client_error("ThrottlingException", 429))
    assert _run_astream(m) == ["answer"]
    assert m.calls == 3 and async_sleeps == [5, 10]


def test_astream_retries_a_dropped_connection(async_sleeps):
    m = _ScriptedStream(ConnectionError("Connection reset by peer"))
    assert _run_astream(m) == ["answer"]
    assert m.calls == 2 and async_sleeps == [1.0]


def test_astream_raises_a_validation_error_at_once(async_sleeps):
    from botocore.exceptions import ClientError
    m = _ScriptedStream(_client_error("ValidationException", 400))
    with pytest.raises(ClientError):
        _run_astream(m)
    assert m.calls == 1 and async_sleeps == []


def test_astream_does_not_retry_after_something_streamed(async_sleeps):
    m = _ScriptedStream(fail_after_chunk=ConnectionError("Connection reset by peer"))
    out = _run_astream(m)
    assert out[0] == "partial" and m.calls == 1 and async_sleeps == []


# -- the lint that found them ----------------------------------------------------

@pytest.mark.parametrize("path", ["app/agents/agent.py", "scripts/memory_quality_score.py"])
def test_retry_loop_lint_no_longer_fires(path):
    from app.utils import script_lint as L
    L.reset_for_tests()
    hints = L.lint_python(open(path, encoding="utf-8").read(), path=path)
    assert "retry_loop" not in [h["id"] for h in hints]
    # Positive control: the rule is live on the old shape.
    assert "retry_loop" in [h["id"] for h in L.lint_python(
        "for i in range(3):\n    try:\n        x = f()\n        break\n"
        "    except Exception:\n        time.sleep(1)\n")]
