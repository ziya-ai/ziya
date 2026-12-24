"""The token baseline is not counted twice and is kept in check by real usage.

Reported 2026-12-24 from a task run: estimated 20,560 for 15,773 billed.
The baseline (tool schemas + the system template) was 13,022 and the same
system prompt was estimated again as 5,433.  Nothing fed the comparison back:
a baseline was probed once per tool set and never looked at again.

Unit half: the helpers and ``TokenCalibrator.baseline_for`` /
``observe_baseline``.  Seam half: the executor's usage handler.
"""
import contextlib
import logging
from unittest.mock import MagicMock, patch

from app.streaming_tool_executor import IterationUsage, StreamingToolExecutor
from app.utils import token_calibrator as tc
from app.utils.token_calibrator import TokenCalibrator

A = [{"name": "mcp_run_shell_command"}, {"name": "file_read"}]
B = A + [{"name": "mcp_get_jira_issue"}]
MARK = tc.CODEBASE_MARKER


def _cal(tmp_path):
    cal = TokenCalibrator(cache_file=str(tmp_path / "cal.json"))
    cal.estimate_tokens = lambda text, model_family=None, **_k: len(text) // 4
    cal.request_save = MagicMock()
    return cal


def _measure(cal, family, tools, tokens):
    """What the executor's baseline block does after a probe."""
    cal.baseline_overhead_tokens[family] = tokens
    cal.baselines_measured.add(family)
    cal.baseline_tool_counts[family] = len(tools)
    cal.record_baseline_tool_names(family, tools)
    cal.remember_baseline(family, tools, tokens)


# ── helpers ─────────────────────────────────────────────────────────────────

def test_the_probe_text_and_the_uncovered_text_partition_the_prompt():
    prompt = f"TEMPLATE\n{MARK}\nFILES and trailing instructions"
    assert tc.framework_system_text(prompt) == f"TEMPLATE\n\n\n{MARK}\n\n(No files selected)"
    assert tc.uncovered_system(prompt, 500) == "\nFILES and trailing instructions"
    # No codebase section: the probe measured all of it, nothing is left.
    assert tc.framework_system_text("ONLY TEMPLATE") == "ONLY TEMPLATE"
    assert tc.uncovered_system("ONLY TEMPLATE", 500) == ""
    # No baseline, or a block list the probe does not measure: all of it.
    assert tc.uncovered_system(prompt, 0) == prompt
    assert tc.uncovered_system(prompt, MagicMock()) == prompt
    blocks = [{"type": "text", "text": "x"}]
    assert tc.framework_system_text(blocks) == "" and tc.uncovered_system(blocks, 500) is blocks


def test_images_and_documents_are_found_at_both_depths():
    text = [{"role": "user", "content": [{"type": "text", "text": "t"}]}, {"role": "user", "content": "s"}]
    assert tc.has_unpriced_blocks(text) is False
    assert tc.has_unpriced_blocks([{"role": "user", "content": [{"type": "image"}]}]) is True
    assert tc.has_unpriced_blocks([{"role": "user", "content": [
        {"type": "tool_result", "content": [{"type": "document"}]}]}]) is True


def test_a_stream_reads_its_own_tool_sets_baseline(tmp_path):
    cal = _cal(tmp_path)
    _measure(cal, "claude", A, 13_000)
    _measure(cal, "claude", B, 154_000)          # B is now the family's current figure
    assert cal.get_baseline_overhead("claude") == 154_000
    assert cal.baseline_for("claude", A) == 13_000
    assert tc.baseline_tokens_for(cal, "claude", A) == 13_000
    assert tc.baseline_tokens_for(cal, "claude") == 154_000
    assert cal.get_baseline_overhead("claude") == 154_000        # reading changed nothing
    assert tc.baseline_tokens_for(MagicMock(), "claude") == 0    # not a number


def test_usage_moves_a_baseline_only_when_the_baseline_dominates(tmp_path):
    cal = _cal(tmp_path)
    _measure(cal, "claude", A, 13_000)
    _measure(cal, "claude", B, 154_000)
    # Content is half the bill: the remainder is not trusted.
    assert cal.observe_baseline("claude", A, 30_000, 15_000) is None
    # Agrees within the dead band.
    assert cal.observe_baseline("claude", A, 14_100, 1_000) is None
    # A tool set with no baseline is not given one.
    assert cal.observe_baseline("claude", [{"name": "other"}], 15_000, 1_000) is None
    assert cal.baseline_for("claude", A) == 13_000 and not cal.request_save.called

    # Billed 15,000 with ~1,000 of content: implied 14,000, a 30% step.
    assert cal.observe_baseline("claude", A, 15_000, 1_000) == 13_300
    assert cal.baseline_for("claude", A) == 13_300
    assert cal.get_baseline_overhead("claude") == 154_000        # B is current; untouched
    cal.request_save.assert_called_once()
    # The current set's figure follows its entry, in both directions.
    assert cal.observe_baseline("claude", B, 145_000, 1_000) == 151_000
    assert cal.get_baseline_overhead("claude") == 151_000
    # Repeated observations converge on the implied value.
    for _ in range(40):
        cal.observe_baseline("claude", A, 15_000, 1_000)
    assert abs(cal.baseline_for("claude", A) - 14_000) <= 14_000 * cal.BASELINE_OBSERVE_DEADBAND


# ── the executor's usage handler ────────────────────────────────────────────

def _executor():
    ex = MagicMock(spec=StreamingToolExecutor)
    ex.model_config = {"token_limit": 200_000, "supports_extended_context": False}
    for name in ("_handle_usage_event", "_track_estimation_accuracy", "_record_calibration"):
        setattr(ex, name, getattr(StreamingToolExecutor, name).__get__(ex))
    ex._estimate_message_tokens = StreamingToolExecutor._estimate_message_tokens
    ex._estimate_content_tokens = StreamingToolExecutor._estimate_content_tokens
    return ex


def _mgr():
    mgr = MagicMock()
    mgr.get_model_id.return_value = "claude-opus"
    mgr.get_model_config.return_value = {"family": "claude"}
    return mgr


@contextlib.contextmanager
def _accuracy_lines():
    records = []

    class _Collector(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    from app.streaming_tool_executor import logger as ste_logger
    ste_logger._ensure_configured()
    target = logging.getLogger("app.streaming_tool_executor")
    handler, prev = _Collector(level=logging.INFO), target.level
    target.addHandler(handler)
    target.setLevel(logging.INFO)
    try:
        yield records
    finally:
        target.removeHandler(handler)
        target.setLevel(prev)


def _track(cal, usage, conversation, system, **kw):
    with _accuracy_lines() as records, \
         patch("app.utils.token_calibrator.get_token_calibrator", return_value=cal), \
         patch("app.agents.models.ModelManager", _mgr()):
        _executor()._track_estimation_accuracy(
            usage, conversation, system, fresh=usage.input_tokens,
            cached=usage.cache_read_tokens,
            total_input=usage.input_tokens + usage.cache_read_tokens, **kw)
    lines = [m for m in records if "ESTIMATE_ACCURACY" in m]
    assert len(lines) == 1, lines                 # control: the comparison ran
    return lines[0]


CONV = [{"role": "user", "content": "x" * 4_000}]                # 1,000 tokens


def test_the_system_template_is_not_estimated_on_top_of_its_baseline(tmp_path):
    cal = _cal(tmp_path)
    _measure(cal, "claude", A, 13_000)
    line = _track(cal, IterationUsage(input_tokens=14_000), CONV, "s" * 8_000, baseline_tools=A)
    assert "est=14,000 actual=14,000 delta=+0" in line
    assert "conv=1,000 system=0 baseline=13,000" in line
    # The codebase section is still priced: 2,000 chars after the marker.
    line = _track(cal, IterationUsage(input_tokens=14_500), CONV,
                  "s" * 8_000 + MARK + "f" * 2_000, baseline_tools=A)
    assert "system=500 baseline=13,000" in line
    # Without a baseline nothing covers the template, so all of it is priced.
    line = _track(_cal(tmp_path / "x"), IterationUsage(input_tokens=3_000), CONV, "s" * 8_000,
                  baseline_tools=A)
    assert "system=2,000 baseline=0" in line


def test_the_stream_uses_its_own_tool_sets_baseline_not_the_familys_current(tmp_path):
    cal = _cal(tmp_path)
    _measure(cal, "claude", A, 13_000)
    _measure(cal, "claude", B, 154_000)
    assert "baseline=13,000" in _track(cal, IterationUsage(input_tokens=14_000), CONV, "", baseline_tools=A)


def test_a_billed_request_corrects_the_baseline(tmp_path):
    cal = _cal(tmp_path)
    _measure(cal, "claude", A, 13_000)
    # Not without the stream's tool set, and not when an image went unpriced.
    _track(cal, IterationUsage(input_tokens=15_000), CONV, "s" * 8_000)
    _track(cal, IterationUsage(input_tokens=15_000),
           CONV + [{"role": "user", "content": [{"type": "image"}]}], "s" * 8_000, baseline_tools=A)
    assert cal.baseline_for("claude", A) == 13_000
    _track(cal, IterationUsage(input_tokens=15_000), CONV, "s" * 8_000, baseline_tools=A)
    assert cal.baseline_for("claude", A) == 13_300


def test_actual_counts_what_a_call_read_from_the_cache_as_well_as_what_it_wrote(tmp_path):
    cal = _cal(tmp_path)
    _measure(cal, "claude", A, 13_000)
    usage = IterationUsage(input_tokens=100, cache_read_tokens=10_000, cache_write_tokens=3_900)
    assert "actual=14,000" in _track(cal, usage, CONV, "", baseline_tools=A)


def test_two_usage_events_of_one_call_are_recorded_once():
    ex = _executor()
    ex._track_estimation_accuracy = MagicMock()
    ex._record_calibration = MagicMock()
    state = {"baseline_tools": A}
    first = MagicMock(input_tokens=2_000, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0)
    second = MagicMock(input_tokens=0, output_tokens=300, cache_read_tokens=0, cache_write_tokens=0)
    usage = IterationUsage()
    with patch("app.utils.handoff_prelude.record_context_pressure"), \
         patch("app.agents.models.ModelManager", _mgr()):
        for event in (first, second):
            ex._handle_usage_event(event, usage, iteration=0, conversation_id="c-dedupe",
                                   conversation=[], system_content="", throttle_state=state)
    assert usage.output_tokens == 300             # control: the second event was handled
    ex._track_estimation_accuracy.assert_called_once()
    ex._record_calibration.assert_called_once()
    assert ex._track_estimation_accuracy.call_args.kwargs["baseline_tools"] is A
    assert ex._record_calibration.call_args.kwargs["baseline_tools"] is A


def test_an_event_without_input_does_not_use_up_the_one_recording():
    ex = _executor()
    ex._track_estimation_accuracy = MagicMock()
    ex._record_calibration = MagicMock()
    state, usage = {}, IterationUsage()
    empty = MagicMock(input_tokens=0, output_tokens=5, cache_read_tokens=0, cache_write_tokens=0)
    full = MagicMock(input_tokens=2_000, output_tokens=5, cache_read_tokens=0, cache_write_tokens=0)
    for event in (empty, full):
        ex._handle_usage_event(event, usage, iteration=0, conversation_id=None,
                               conversation=[], system_content="", throttle_state=state)
    ex._record_calibration.assert_called_once()
    assert ex._record_calibration.call_args.args[-1] == 2_000   # total_input of the event with input


def test_file_tokens_are_split_over_the_text_the_baseline_does_not_cover():
    cal = MagicMock()
    cal.get_baseline_overhead.return_value = 1_000
    cal.plausible_band.return_value = (TokenCalibrator.MIN_CHARS_PER_TOKEN,
                                       TokenCalibrator.MAX_CHARS_PER_TOKEN)
    ex = _executor()
    ex._extract_file_contents_from_messages = MagicMock(return_value={"a.py": "f" * 3_000})
    with patch("app.utils.token_calibrator.get_token_calibrator", return_value=cal), \
         patch("app.agents.models.ModelManager", _mgr()):
        ex._record_calibration(IterationUsage(input_tokens=2_000), "c", [
            {"role": "user", "content": "f" * 3_000}], "T" * 6_000, 2_000, 0, 2_000)
    # 2,000 billed - 1,000 baseline = 1,000 for 3,000 chars of files.  With
    # the template's 6,000 chars in the split it came out as 333.
    cal.record_actual_usage.assert_called_once()
    assert cal.record_actual_usage.call_args.kwargs["actual_tokens"] == 1_000
