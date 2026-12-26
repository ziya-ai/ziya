"""The baseline probe (app/agents/turn_loop/baseline.py).

These replace source-text assertions that sliced the probe block out of
``streaming_tool_executor.py`` (in test_baseline_single_flight,
test_baseline_per_toolset, test_baseline_excludes_deferred_tools and
test_request_tool_defs).  The same properties are asserted here by running
the code.  That the turn loop reaches it is asserted by the
``baseline_probe_with_conversation`` scenario of
tests/test_stream_loop_characterization.py and by the wiring test below.
"""
import asyncio
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from app.agents.turn_loop.baseline import establish_baseline
from app.utils import baseline_single_flight as bsf
from app.utils.mcp_ondemand import TOOL_SEARCH_TYPE
from app.utils.token_calibrator import TokenCalibrator
from tests.turn_loop_source import executor_module_source

ROOT = Path(__file__).resolve().parents[1]
FAMILY = "claude"
TOOLS = [{"name": "mcp_file_read", "description": "d"},
         {"name": "mcp_far_tool", "defer_loading": True},
         {"type": TOOL_SEARCH_TYPE, "name": "tool_search_tool_regex"}]


@pytest.fixture(autouse=True)
def _no_claims_left_over():
    for fam in bsf.in_flight():
        bsf.release(fam)
    yield
    for fam in bsf.in_flight():
        bsf.release(fam)


@pytest.fixture
def cal(tmp_path):
    return TokenCalibrator(cache_file=str(tmp_path / "cal.json"))


class _Provider:
    def __init__(self, result=5000, raises=None, gate=None):
        self.result, self.raises, self.gate = result, raises, gate
        self.calls = []
        self.in_flight_at_probe = None
        self.entered = threading.Event()

    def measure_baseline_tokens(self, system_text, tools):
        self.in_flight_at_probe = set(bsf.in_flight())
        self.calls.append((system_text, tools))
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(5)
        if self.raises:
            raise self.raises
        return self.result


@pytest.mark.asyncio
async def test_the_claim_is_held_during_the_probe_and_released_after(cal):
    p = _Provider()
    assert await establish_baseline(p, cal, FAMILY, "sys", TOOLS) is True
    assert len(p.calls) == 1                       # the probe ran
    assert p.in_flight_at_probe == {FAMILY}        # claimed before it
    assert bsf.in_flight() == set()                # released after it


@pytest.mark.asyncio
async def test_a_turn_without_the_claim_skips_the_probe_and_leaves_the_claim(cal):
    assert bsf.try_claim(FAMILY) is True           # another turn is probing
    p = _Provider()
    assert await establish_baseline(p, cal, FAMILY, "sys", TOOLS) is False
    assert p.calls == []
    assert FAMILY not in cal.baselines_measured
    assert bsf.in_flight() == {FAMILY}             # not ours to release


@pytest.mark.asyncio
async def test_a_failing_probe_releases_the_claim_and_does_not_raise(cal):
    p = _Provider(raises=RuntimeError("ValidationException"))
    assert await establish_baseline(p, cal, FAMILY, "sys", TOOLS) is True
    assert len(p.calls) == 1
    assert bsf.in_flight() == set()
    assert FAMILY not in cal.baselines_measured    # nothing recorded


@pytest.mark.asyncio
async def test_cancellation_during_the_probe_releases_the_claim(cal):
    gate = threading.Event()
    p = _Provider(gate=gate)
    task = asyncio.ensure_future(establish_baseline(p, cal, FAMILY, "sys", TOOLS))
    try:
        while not p.entered.is_set():
            await asyncio.sleep(0.01)
        assert bsf.in_flight() == {FAMILY}         # control: the probe is running
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert bsf.in_flight() == set()
    finally:
        gate.set()


@pytest.mark.asyncio
async def test_measured_and_keyed_on_the_tools_in_context(cal):
    p = _Provider(result=7777)
    await establish_baseline(p, cal, FAMILY, "sys", TOOLS)
    _system, probed = p.calls[0]
    # Deferred tools and the tool-search entry are not measured or counted.
    assert [t.get("name") for t in probed] == ["mcp_file_read"]
    assert cal.baseline_tool_counts[FAMILY] == 1
    assert cal.baseline_overhead_tokens[FAMILY] == 7777
    assert FAMILY in cal.baselines_measured
    # The names are kept with the baseline, normalised.
    assert cal.baseline_tool_names[FAMILY] == ["file_read"]
    # Remembered per tool set: the same set is recalled, another is not.
    assert cal.recall_baseline(FAMILY, [{"name": "mcp_file_read", "description": "d"}])
    assert not cal.recall_baseline(FAMILY, [{"name": "mcp_other"}])


@pytest.mark.asyncio
async def test_probe_then_remember_then_save(cal):
    order = []
    p = _Provider()
    real_measure = p.measure_baseline_tokens
    p.measure_baseline_tokens = lambda s, t: (order.append("probe"), real_measure(s, t))[1]
    with patch.object(cal, "remember_baseline",
                      side_effect=lambda *a: order.append("remember")), \
            patch.object(cal, "request_save", side_effect=lambda: order.append("save")):
        await establish_baseline(p, cal, FAMILY, "sys", TOOLS)
    assert order == ["probe", "remember", "save"]


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [None, _Provider(result=None)])
async def test_an_unmeasurable_backend_is_estimated_from_sizes(cal, provider):
    system = "s" * 3500
    await establish_baseline(provider, cal, FAMILY, system, [])
    # No tools: the estimate is the system text at 3.5 chars per token.
    assert cal.baseline_overhead_tokens[FAMILY] == 1000
    assert bsf.in_flight() == set()


def test_the_loop_calls_the_probe_and_keeps_no_copy():
    src = executor_module_source()
    assert "await establish_baseline(" in src
    assert "_bsf.try_claim(" not in src
    assert "measure_baseline_tokens" not in src[src.index("async def run_turn("):]
