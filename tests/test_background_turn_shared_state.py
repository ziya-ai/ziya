"""A background turn must leave the conversation's own per-turn records alone.

"Ask the model to draft it" (app/utils/background_turn.py) runs a second turn
under the SAME conversation id, beside a turn that may still be running.  It
used to share everything keyed by that id:

  * the per-turn tool-call count was reset (a runaway live turn got a fresh
    budget);
  * the automatic-handoff turn state was cleared at its iteration 0 (a live
    turn already handed off could be handed off a second time);
  * the server-started mark was removed (automatic handoff switched off for
    the rest of a live unattended turn) and the turn's file selection replaced;
  * the context-pressure, overflow and fold-savings records were overwritten
    with the draft turn's, measured on another model.

Each layer is tested at its seam, with a positive control showing an ordinary
turn still writes the record.
"""
import asyncio
import inspect
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("ZIYA_ENABLE_MCP", "false")

from app.providers.base import ErrorEvent, ErrorType  # noqa: E402
from app.streaming_tool_executor import IterationUsage, StreamingToolExecutor  # noqa: E402
from app.utils import auto_handoff as ah  # noqa: E402
from app.utils import background_turn as bt  # noqa: E402
from app.utils import chat_spawn  # noqa: E402
from app.utils import handoff_prelude as hp  # noqa: E402
from app.utils import tool_history_rewrite as thr  # noqa: E402
from tests.test_await_diff_apply import CONV, _Provider, _final, _make_executor  # noqa: E402

BG_KEY = bt.feedback_key(CONV)


@pytest.fixture(autouse=True)
def _clean():
    def wipe():
        hp.clear_pressure_cache()
        thr.clear_fold_savings()
        ah._reset_for_tests()
        chat_spawn._server_turns.discard(CONV)
        chat_spawn._turn_files.pop(CONV, None)
    wipe()
    yield
    wipe()


# ── helper ────────────────────────────────────────────────────────────────

def test_owns_key_is_true_only_for_the_conversations_background_key():
    assert bt.owns_key(BG_KEY, CONV)
    assert not bt.owns_key(None, CONV)
    assert not bt.owns_key(CONV, CONV)
    # A Task Card block has a feedback key of its own; it is not a background turn.
    assert not bt.owns_key("run-1:block-2", CONV)
    assert not bt.owns_key(BG_KEY, None)


# ── fold savings ──────────────────────────────────────────────────────────

def test_a_replay_that_does_not_record_leaves_the_fold_savings():
    thr.record_fold_savings(CONV, 900_000)
    thr.rewrite_tool_history([], elide_redundant=False, fold=False,
                             conversation_id=CONV, record_savings=False)
    assert thr._fold_savings[CONV] == 900_000
    # Positive control: the conversation's own replay records what it folded.
    thr.rewrite_tool_history([], elide_redundant=False, fold=False, conversation_id=CONV)
    assert thr._fold_savings[CONV] == 0


# ── automatic handoff ─────────────────────────────────────────────────────

def _arm():
    ah._turns[CONV] = ah._Turn(done=True, continuation_id="cont-1")
    hp._overflowed.add(CONV)


def test_a_background_first_iteration_keeps_the_live_turns_handoff_state():
    _arm()
    step = asyncio.run(ah.at_iteration(CONV, 0, background=True))
    assert step.action == "continue" and not step.notice
    assert ah._turns[CONV].continuation_id == "cont-1"
    assert CONV in hp._overflowed
    # Positive control: an ordinary turn's first iteration starts clean.
    asyncio.run(ah.at_iteration(CONV, 0))
    assert CONV not in ah._turns and CONV not in hp._overflowed


def test_a_background_turn_is_never_handed_off_even_over_the_hard_ratio():
    started = []

    async def start(*a):
        started.append(a)
        return "t"

    step = asyncio.run(ah.at_iteration(CONV, 3, pressure=0.99, server_turn=True,
                                       start_turn=start, background=True))
    assert step.action == "continue" and started == [] and CONV not in ah._turns


# ── the executor ──────────────────────────────────────────────────────────

def _bare(background):
    inst = StreamingToolExecutor.__new__(StreamingToolExecutor)
    inst.model_config = {"token_limit": 1_000_000}
    if background is not None:
        inst._background_turn = background
    return inst


def _usage(input_tokens):
    return SimpleNamespace(input_tokens=input_tokens, output_tokens=10,
                           cache_read_tokens=0, cache_write_tokens=0)


@patch("app.streaming_tool_executor.StreamingToolExecutor._record_calibration", return_value="")
@patch("app.streaming_tool_executor.StreamingToolExecutor._track_estimation_accuracy")
@patch("app.agents.models.ModelManager.get_model_settings", return_value={})
def test_billed_usage_of_a_background_turn_is_not_the_conversations_pressure(_s, _a, _c):
    hp.record_context_pressure(CONV, 650_000, 1_000_000, chars=1_950_000)
    kw = dict(iteration=1, conversation_id=CONV, conversation=[], system_content="",
              throttle_state={})
    _bare(True)._handle_usage_event(_usage(120_000), IterationUsage(), **kw)
    assert hp.get_context_pressure_detail(CONV) == (650_000, 1_000_000)
    assert hp.get_context_pressure_chars(CONV) == 1_950_000
    # Positive control, on an executor that never ran the loop (attribute unset).
    _bare(None)._handle_usage_event(_usage(120_000), IterationUsage(), **kw)
    assert hp.get_context_pressure_detail(CONV) == (120_000, 1_000_000)


@patch("app.agents.models.ModelManager.get_model_settings", return_value={})
def test_a_rejected_background_prompt_does_not_mark_the_conversation_overflowed(_s):
    msg = "prompt is too long: 1003527 tokens > 1000000 maximum"
    hp.record_context_pressure(CONV, 650_000, 1_000_000)
    _bare(True)._record_overflow_pressure(CONV, msg)
    assert hp.get_context_pressure_detail(CONV) == (650_000, 1_000_000)
    assert CONV not in hp._overflowed
    _bare(False)._record_overflow_pressure(CONV, msg)          # positive control
    assert hp.get_context_pressure_detail(CONV) == (1_003_527, 1_000_000)
    assert CONV in hp._overflowed


async def _loop(script, **kw):
    """The real stream_with_tools loop; returns the mcp manager it used."""
    provider = _Provider(script)
    ex = _make_executor(provider)
    mgr = MagicMock()
    mgr.is_initialized = True

    async def drive():
        n = 0
        async for _ in ex.stream_with_tools(
                messages=[{"role": "user", "content": "Go"}], tools=[],
                conversation_id=CONV, **kw):
            n += 1
            if n > 400:
                break

    with patch("app.mcp.manager.get_mcp_manager", return_value=mgr), \
         patch("app.streaming_tool_executor.StreamingToolExecutor._FEEDBACK_GRACE_SECONDS", 0,
               create=True):
        await asyncio.wait_for(drive(), 20)
    return provider, mgr


@pytest.mark.asyncio
async def test_the_loop_of_a_background_turn_touches_none_of_the_live_turns_records():
    _arm()
    provider, mgr = await _loop([_final()], feedback_key=BG_KEY, hold_for_diff_apply=False)
    assert len(provider.calls) == 1                       # the turn ran
    # The per-turn tool-call counter of the conversation's own turn is left
    # alone; the background turn is counted under, and resets, its own key
    # (tests/test_background_turn_tool_access.py).
    assert CONV not in [c.args[0] for c in mgr.reset_turn_tool_count.call_args_list]
    assert ah._turns[CONV].continuation_id == "cont-1"
    assert CONV in hp._overflowed


@pytest.mark.asyncio
async def test_positive_control_an_ordinary_turn_resets_them():
    _arm()
    provider, mgr = await _loop([_final()])
    assert len(provider.calls) == 1
    mgr.reset_turn_tool_count.assert_called_once_with(CONV)
    assert CONV not in ah._turns and CONV not in hp._overflowed


@pytest.mark.asyncio
async def test_a_context_limit_rejection_in_a_background_loop_is_not_recorded():
    rejected = [ErrorEvent(message="prompt is too long: 1003527 tokens > 1000000 maximum",
                           error_type=ErrorType.CONTEXT_LIMIT, retryable=False)]
    with patch("app.agents.models.ModelManager.get_model_settings", return_value={}):
        await _loop([rejected], feedback_key=BG_KEY, hold_for_diff_apply=False)
        assert CONV not in hp._overflowed
        await _loop([rejected])                           # positive control
        assert CONV in hp._overflowed


# ── stream_chunks / the prompt builder ────────────────────────────────────
# Neither is runnable without a model and a project, so these are source
# contracts, scoped to the function and anchored on the identifiers.

def test_note_turn_files_semantics_the_guards_protect():
    chat_spawn.note_turn_files(CONV, [], server_started=True)
    assert chat_spawn.is_server_turn(CONV)
    # What a background request did: stream_chunks passed server_started=False.
    chat_spawn.note_turn_files(CONV, ["a.py"], server_started=False)
    assert not chat_spawn.is_server_turn(CONV)


def _call_args(src: str, name: str):
    out, at = [], 0
    while True:
        at = src.find(name + "(", at)
        if at < 0:
            return out
        depth, i = 0, at + len(name)
        while True:
            depth += src[i] == "("
            depth -= src[i] == ")"
            i += 1
            if depth == 0:
                break
        out.append(src[at:i])
        at = i


def test_stream_chunks_does_not_note_files_for_a_background_turn_and_tells_the_builder():
    import app.server as server
    src = inspect.getsource(server.stream_chunks)
    flag = src.index("_background = background_turn.in_config(body)")
    note = src.index("note_turn_files(conversation_id")
    assert flag < note, "the turn's files are noted before the background flag is known"
    assert "if not _background:" in src[flag:note]
    (build,) = [c for c in _call_args(src, "run_on_turn_executor")
                if "build_messages_for_streaming" in c]
    assert "background=_background" in build


def test_the_prompt_builder_records_nothing_for_a_background_turn():
    import app.server as server
    fn = server.build_messages_for_streaming
    assert inspect.signature(fn).parameters["background"].default is False
    src = inspect.getsource(fn)
    (rewrite,) = _call_args(src, "rewrite_tool_history")
    assert "record_savings=not background" in rewrite
    for name in ("note_turn_files", "record_context_pressure"):
        (call,) = _call_args(src, name)
        guard = src[:src.index(call)].rstrip().splitlines()[-1]
        assert "not background" in guard, f"{name} is not guarded: {guard!r}"
