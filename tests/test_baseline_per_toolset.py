"""A baseline is kept per tool set, so tool sets do not evict each other.

Observed 2026-12-13: the calibration file held ``claude: 112,282 tokens, 202
tools`` while a probe in the same hour measured 59,296 for the same family.
The baseline is one figure per model family and was invalidated whenever the
in-context tool count differed, so two conversations with different tool
sets (bench placements, agent scope, task allowlists) each replaced the
other's figure and paid a provider probe to do it, on alternate turns.

Unit half: ``TokenCalibrator.recall_baseline`` / ``remember_baseline``.
Seam half: the executor decides with ``recall_baseline`` and records with
``remember_baseline`` (source assertions; the block runs in a live stream).
"""
import json
from pathlib import Path

from app.utils.token_calibrator import TokenCalibrator

ROOT = Path(__file__).resolve().parents[1]

A = [{"name": "mcp_run_shell_command"}, {"name": "file_read"}]
B = A + [{"name": "mcp_get_jira_issue"}]


def _measure(cal, family, tools, tokens):
    """What the executor's baseline block does after a probe."""
    cal.baseline_overhead_tokens[family] = tokens
    cal.baselines_measured.add(family)
    cal.baseline_tool_counts[family] = len(tools)
    cal.record_baseline_tool_names(family, tools)
    cal.remember_baseline(family, tools, tokens)


def _cal(tmp_path):
    return TokenCalibrator(cache_file=str(tmp_path / "cal.json"))


def test_two_tool_sets_alternate_without_a_second_probe(tmp_path):
    cal = _cal(tmp_path)
    probes = 0
    for tools, tokens in [(A, 59_296), (B, 112_282)] * 5:
        if not cal.recall_baseline("claude", tools):
            probes += 1
            _measure(cal, "claude", tools, tokens)
        # The figure in force is this turn's tool set's, not the other's.
        assert cal.get_baseline_overhead("claude") == tokens
        assert cal.baseline_tool_counts["claude"] == len(tools)
        assert cal.get_baseline_tool_names("claude") == cal._toolset_names(tools)
    # Positive control: both sets were measured.  Before: 10 probes.
    assert probes == 2


def test_an_unmeasured_set_and_an_unmeasured_family_ask_for_a_probe(tmp_path):
    cal = _cal(tmp_path)
    assert cal.recall_baseline("claude", A) is False
    _measure(cal, "claude", A, 1000)
    assert cal.recall_baseline("claude", A) is True
    assert cal.recall_baseline("claude", B) is False          # same family, other set
    assert cal.recall_baseline("nova", A) is False            # other family
    assert cal.get_baseline_overhead("claude") == 1000        # a miss changes nothing
    # Same count, different names: not the same set (the count check missed it).
    swapped = [{"name": "file_read"}, {"name": "mcp_search"}]
    assert len(swapped) == len(A)
    assert cal.recall_baseline("claude", swapped) is False


def test_names_are_compared_normalized_and_order_free(tmp_path):
    cal = _cal(tmp_path)
    _measure(cal, "claude", A, 1000)
    assert cal.recall_baseline("claude", [{"name": "mcp_file_read"}, {"name": "run_shell_command"}])


def test_a_baseline_saved_before_the_store_existed_is_not_probed_again(tmp_path):
    cal = _cal(tmp_path)
    # Legacy state: current baseline with names, empty per-tool-set store.
    cal.baseline_overhead_tokens["claude"] = 700
    cal.baselines_measured.add("claude")
    cal.baseline_tool_counts["claude"] = len(A)
    cal.record_baseline_tool_names("claude", A)
    assert cal.baseline_by_toolset == {}
    assert cal.recall_baseline("claude", A) is True
    # ...and it survives being displaced by another set.
    assert cal.recall_baseline("claude", B) is False
    _measure(cal, "claude", B, 900)
    assert cal.recall_baseline("claude", A) is True
    assert cal.get_baseline_overhead("claude") == 700
    # A baseline with no names recorded cannot be matched: measured again.
    cal.baseline_tool_names.pop("claude")
    cal.baseline_by_toolset.clear()
    assert cal.recall_baseline("claude", A) is False


def test_the_store_is_bounded_and_drops_the_least_recently_used(tmp_path):
    cal = _cal(tmp_path)
    keep = cal.BASELINE_TOOLSETS_KEPT
    sets = [[{"name": f"t{i}"}] for i in range(keep + 3)]
    for i, tools in enumerate(sets):
        cal.remember_baseline("claude", tools, 100 + i)
        cal.baseline_by_toolset["claude"][cal._toolset_key(cal._toolset_names(tools))]["at"] = i
    cal.remember_baseline("claude", sets[-1], 999)            # triggers a trim
    assert len(cal.baseline_by_toolset["claude"]) == keep
    assert cal.recall_baseline("claude", sets[0]) is False    # oldest gone
    assert cal.recall_baseline("claude", sets[-1]) is True


def test_the_store_survives_a_restart_and_merges_with_the_file(tmp_path):
    cal = _cal(tmp_path)
    _measure(cal, "claude", A, 59_296)
    _measure(cal, "claude", B, 112_282)
    cal._save_calibration_data()
    on_disk = json.loads((tmp_path / "cal.json").read_text())
    assert len(on_disk["baseline_by_toolset"]["claude"]) == 2

    # Another process that measured neither set must not erase them on save.
    other = _cal(tmp_path)
    other.baseline_by_toolset.clear()
    other._save_calibration_data()

    fresh = _cal(tmp_path)
    assert fresh.recall_baseline("claude", A) is True
    assert fresh.get_baseline_overhead("claude") == 59_296
    assert fresh.recall_baseline("claude", B) is True
    assert fresh.get_baseline_overhead("claude") == 112_282


def test_malformed_persisted_entries_are_dropped(tmp_path):
    raw = {"claude": {"k1": {"tokens": 5, "tool_names": ["a"]}, "k2": {"tokens": 0, "tool_names": []},
                      "k3": "junk"}, "nova": "junk"}
    assert TokenCalibrator._valid_toolsets(raw) == {"claude": {"k1": {"tokens": 5, "tool_names": ["a"]}}}
    assert TokenCalibrator._valid_toolsets(None) == {}


def test_executor_decides_with_recall_and_records_with_remember():
    src = (ROOT / "app" / "streaming_tool_executor.py").read_text()
    check = src[src.index("should_establish_baseline = False"):src.index("hallucination_retries = 0")]
    assert "calibrator.recall_baseline(" in check
    assert "in_context_tools(bedrock_tools)" in check
    # The count comparison that made tool sets evict each other is gone.
    assert "previous_tool_count" not in check
    start = src.index("if should_establish_baseline:")
    block = src[start:src.index("iterations_remaining = max_iterations - iteration", start)]
    probe = block.index("_measure(baseline_system_text, _baseline_tools)")
    remember = block.index("calibrator.remember_baseline(model_family, _baseline_tools, baseline_tokens)")
    assert probe < remember < block.index("calibrator.request_save()")
