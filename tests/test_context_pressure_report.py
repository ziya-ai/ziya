"""scripts/context_pressure_report.py: the report a user runs on another
machine to measure how full conversations get.  Asserted on what main()
writes and prints from snapshot files in the format context_debug persists.
"""
import json
import time

import pytest

from scripts import context_pressure_report as cpr

M = 1_000_000
SECRET_ID = "3f9a1c04-conversation-id"
SECRET_TEXT = "ValidationException secret-marker"


def call(ts, it, tokens, limit=M, conv_chars=1000):
    return {"iteration": it, "timestamp": ts, "total_input_tokens": tokens,
            "effective_limit": limit, "is_failure": False, "is_estimated": False,
            "system_chars": 500, "conversation_chars": conv_chars, "message_count": 3}


def refusal(ts, said_tokens, limit=M, estimate=400_000):
    return {"iteration": 0, "timestamp": ts, "total_input_tokens": estimate,
            "effective_limit": None, "is_failure": True, "is_estimated": True,
            "system_chars": 900, "conversation_chars": 4000, "message_count": 9,
            "note": f"FAILED before any usage event [custom_bedrock]: {SECRET_TEXT} "
                    f"prompt is too long: {said_tokens} tokens > {limit} maximum"}


@pytest.fixture
def home(tmp_path):
    snaps = tmp_path / "debug" / "context_snapshots"
    snaps.mkdir(parents=True)
    t = time.time() - 3 * 86400
    # A: a turn that climbs to 96%, is refused mid-turn, then a new turn
    # an hour later starts at 70% with less conversation text.
    a = [call(t, 0, 700_000), call(t + 60, 1, 900_000, conv_chars=5000),
         call(t + 120, 2, 960_000, conv_chars=6000), refusal(t + 180, 1_004_000),
         call(t + 3600, 0, 700_000, conv_chars=3000)]
    # B: refused at a turn's start, never sent to again; 200k model.
    b = [refusal(t + 10, 214_000, limit=200_000)]
    (snaps / f"{SECRET_ID}.json").write_text(json.dumps(
        {"conversation_id": SECRET_ID, "requests": [], "iterations": a}))
    (snaps / "b.json").write_text(json.dumps({"conversation_id": "b", "iterations": b}))
    (snaps / "broken.json").write_text("{not json")
    return tmp_path


def run(home, tmp_path, capsys, *extra):
    out = tmp_path / "report.json"
    assert cpr.main(["--home", str(home), "--out", str(out), *extra]) == 0
    return json.loads(out.read_text()), capsys.readouterr().out, out.read_text()


def test_report_counts_bands_refusals_and_the_trim(home, tmp_path, capsys):
    rep, printed, raw = run(home, tmp_path, capsys)
    meta = rep["meta"]
    assert (meta["snapshot_files"], meta["unreadable_files"]) == (3, 1)
    assert (meta["accepted_calls"], meta["refused_calls"]) == (4, 2)
    assert meta["accepted_calls_recorded"] is True

    accepted = {}
    for w in rep["weekly"]:
        for pos, bands in w["accepted"].get(str(M), {}).items():
            for b, n in bands.items():
                accepted[(pos, b)] = accepted.get((pos, b), 0) + n
    assert accepted == {("turn_start", "65-80"): 2, ("mid_turn", "90-95"): 1,
                        ("mid_turn", "95-100"): 1}
    assert sum(w["refused"] for w in rep["weekly"]) == 2
    assert sum(sum(p["conversations"].values()) for p in rep["peaks"]) == 1

    mid, = [r for r in rep["refusals"] if r["position"] == "mid_turn"]
    # The provider's count from the error line, not the char estimate.
    assert (mid["tokens"], mid["limit"], mid["over"], mid["provider_counted"]) == (
        1_004_000, M, 4_000, True)
    assert (mid["previous_accepted_pct"], mid["next_accepted_pct"]) == (96.0, 70.0)
    # 9 messages against the previous call's 3: not the same stream of calls.
    assert mid["previous_same_stream_pct"] is None

    start, = [r for r in rep["refusals"] if r["position"] == "turn_start"]
    assert (start["limit"], start["over"], start["calls_after"]) == (200_000, 14_000, 0)
    assert start["next_accepted_pct"] is None

    trim, = rep["trim"]
    assert trim["previous_call_band"] == "95-100" and trim["turns"] == 1
    assert (trim["median_previous_pct"], trim["median_start_pct"]) == (96.0, 70.0)
    assert trim["started_10_points_lower"] == 1 and trim["started_at_85_or_more"] == 0
    assert trim["conversation_text_shrank"] == 1
    assert "mid_turn" in printed and "Wrote" in printed


def test_previous_call_of_the_same_stream_is_found_past_an_interleaved_one(tmp_path, capsys):
    snaps = tmp_path / "debug" / "context_snapshots"
    snaps.mkdir(parents=True)
    t = time.time() - 3600
    big = dict(call(t, 40, 990_000, conv_chars=3900), message_count=7)
    other = dict(call(t + 5, 3, 93_000, conv_chars=100), message_count=2)   # a second stream
    (snaps / "x.json").write_text(json.dumps(
        {"conversation_id": "x", "iterations": [big, other, refusal(t + 10, 1_004_000)]}))
    rep, _, _ = run(tmp_path, tmp_path, capsys)
    r, = rep["refusals"]
    assert r["previous_accepted_pct"] == 9.3            # the interleaved call
    assert (r["previous_same_stream_pct"], r["previous_same_stream_added_chars"]) == (99.0, 100)


def test_report_carries_no_conversation_id_or_error_text(home, tmp_path, capsys):
    rep, printed, raw = run(home, tmp_path, capsys)
    # Control: the note was read (its numbers are in the report).
    assert any(r["tokens"] == 1_004_000 for r in rep["refusals"])
    for text in (raw, printed):
        assert SECRET_ID not in text and "secret-marker" not in text
        assert "ValidationException" not in text


def test_a_machine_without_detailed_capture_reports_refusals_and_says_so(tmp_path, capsys):
    snaps = tmp_path / "debug" / "context_snapshots"
    snaps.mkdir(parents=True)
    (snaps / "x.json").write_text(json.dumps(
        {"conversation_id": "x", "iterations": [refusal(time.time() - 60, 1_050_000)]}))
    rep, printed, _ = run(tmp_path, tmp_path, capsys)
    assert rep["meta"]["accepted_calls_recorded"] is False and len(rep["refusals"]) == 1
    assert "detailed capture was off" in printed


def test_since_days_and_a_missing_directory(home, tmp_path, capsys):
    rep, _, _ = run(home, tmp_path, capsys, "--since-days", "1")
    assert rep["meta"]["accepted_calls"] == 0 and rep["refusals"] == []
    assert cpr.main(["--home", str(tmp_path / "nowhere")]) == 2
