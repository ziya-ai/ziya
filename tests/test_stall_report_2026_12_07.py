"""Stall reports of 2026-12-07: the default executor was full of turn
checkpoints rewriting unchanged frames, an analyze input was parsed by
pandas' pure-Python CSV engine for over 16 s, the event loop formatted the
whole accumulated tool input on every input_json_delta, and a "7,830 ms
garbage collection" could not be told from a GIL wait."""
import asyncio
import inspect
import json
import threading
import time

import pandas as pd
import pytest

import app.agents.chat_turn_relay as relay
import app.agents.chat_turn_store as store
from app.utils import dataset_store as ds
from app.utils import stall_watchdog as sw


def content(text):
    return f"data: {json.dumps({'content': text})}\n\n"


@pytest.fixture(autouse=True)
def _clean():
    relay._reset_for_tests()
    yield
    relay._reset_for_tests()


def _cancel(turn):
    if turn.checkpoint_task is not None:
        turn.checkpoint_task.cancel()


# ── turn checkpoints ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_checkpoint_with_no_new_frames_writes_only_the_status(monkeypatch):
    turn = relay._Turn("ck-1", None)
    await relay._publish(turn, content("answer so far"))
    written, real = [], store._write
    monkeypatch.setattr(store, "_write", lambda p, d: (written.append(p.name), real(p, d))[1])

    await relay._checkpoint_now(turn)
    assert written == ["ck-1.frames.json", "ck-1.status.json"]      # control: first save
    written.clear()
    await relay._checkpoint_now(turn)
    assert written == ["ck-1.status.json"]                          # nothing new
    written.clear()
    await relay._publish(turn, relay._HEARTBEAT_FRAME)              # changes the buffer
    await relay._checkpoint_now(turn)
    assert written == ["ck-1.frames.json", "ck-1.status.json"]
    rec = store.load_status("ck-1")
    frames = store.load_frames("ck-1", rec["turn_id"])["frames"]
    assert frames == [content("answer so far"), relay._HEARTBEAT_FRAME]
    _cancel(turn)


@pytest.mark.asyncio
async def test_a_repeated_keepalive_schedules_no_checkpoint(monkeypatch):
    calls = []
    monkeypatch.setattr(relay, "_schedule_checkpoint", lambda t, delay=None: calls.append(delay))
    turn = relay._Turn("ck-2", None)
    await relay._publish(turn, content("a"))
    await relay._publish(turn, relay._HEARTBEAT_FRAME)
    assert len(calls) == 2                                          # control: changes schedule
    await relay._publish(turn, relay._HEARTBEAT_FRAME)
    await relay._publish(turn, relay._HEARTBEAT_FRAME)
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_checkpoints_run_on_their_own_pool(monkeypatch):
    names = []
    monkeypatch.setattr(store, "save",
                        lambda status, frames, dropped: names.append(threading.current_thread().name))
    turn = relay._Turn("ck-3", None)
    await relay._publish(turn, content("a"))
    await relay._checkpoint_now(turn)
    assert len(names) == 1 and names[0].startswith("ziya-turn-ckpt")
    _cancel(turn)


def test_the_shutdown_flush_still_writes_the_frames(monkeypatch):
    turn = relay._Turn("ck-4", None)
    relay._record(turn, content("partial"))
    relay._turns["ck-4"] = turn
    assert relay.flush_unfinished_sync() == ["ck-4"]
    rec = store.load_status("ck-4")
    assert store.load_frames("ck-4", rec["turn_id"])["frames"] == [content("partial")]


# ── CSV ingest ────────────────────────────────────────────────────────────

def _engines(monkeypatch):
    seen, real = [], pd.read_csv
    monkeypatch.setattr(pd, "read_csv", lambda *a, **k: (seen.append(k.get("engine")), real(*a, **k))[1])
    return seen, real


def test_a_csv_is_read_by_the_c_engine_with_the_same_result(tmp_path, monkeypatch):
    p = tmp_path / "t.csv"
    p.write_text('name;value;note\nalpha;1;"x;y"\nbeta;2;\n', encoding="utf-8")
    seen, real = _engines(monkeypatch)
    df, _, _ = ds._read_path(p)
    assert seen == ["c"]
    expected = real(p, sep=None, engine="python", keep_default_na=False, na_values=ds.CSV_NA_VALUES)
    pd.testing.assert_frame_equal(df, expected)
    assert df["note"].tolist()[0] == "x;y"


def test_a_bom_is_not_part_of_the_first_column_name(tmp_path, monkeypatch):
    p = tmp_path / "b.csv"
    p.write_bytes(b"\xef\xbb\xbfa,b\n1,2\n")
    seen, _ = _engines(monkeypatch)
    df, _, _ = ds._read_path(p)
    assert seen == ["c"] and list(df.columns) == ["a", "b"]


def test_a_csv_whose_delimiter_cannot_be_sniffed_uses_the_python_engine(tmp_path, monkeypatch):
    # csv.Sniffer reads almost any line (it picks 'y' for "only"), as pandas'
    # python engine does on the same line; make our sniff fail to reach the
    # fallback.  Only the first call: pandas' python engine sniffs again.
    import csv
    real, calls = csv.Sniffer.sniff, []

    def no_dialect(self, sample, delimiters=None):
        calls.append(1)
        if len(calls) == 1:
            raise csv.Error("Could not determine delimiter")
        return real(self, sample, delimiters)
    monkeypatch.setattr(csv.Sniffer, "sniff", no_dialect)
    p = tmp_path / "one.csv"
    p.write_text("only,col\nx,1\ny,2\n", encoding="utf-8")
    seen, _ = _engines(monkeypatch)
    assert ds._sniff_csv_sep(p) is None
    calls.clear()
    assert seen == []                                               # control: nothing read yet
    ds._read_path(p)
    assert seen == ["python"]


# ── the event loop's tool-input deltas ────────────────────────────────────

def test_no_log_line_formats_the_accumulated_tool_input():
    import app.streaming_tool_executor as ste
    src = inspect.getsource(ste)
    assert "JSON_DELTA" in src                                      # control: the branch is there
    assert "JSON_ACCUMULATED" not in src
    assert "['partial_json']}'" not in src


# ── garbage collection: wall time against the collector's CPU ─────────────

def test_a_collection_records_the_collecting_threads_cpu():
    g = sw.GcPauses()
    g("start", {})
    time.sleep(0.2)                                                 # a finalizer waiting
    g("stop", {"generation": 0})
    secs, gen, cpu = g.longest_since(0)
    assert gen == 0 and secs >= 0.2 and cpu < 0.1
    busy = sw.GcPauses()             # its own record: longest_since returns the longest
    busy("start", {})
    end = time.monotonic() + 0.2
    while time.monotonic() < end:
        sum(range(2000))
    busy("stop", {"generation": 1})
    secs, gen, cpu = busy.longest_since(0)
    assert gen == 1 and cpu >= 0.5 * secs
