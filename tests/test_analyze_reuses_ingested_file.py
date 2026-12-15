"""``analyze`` ingests an unchanged input file once, and a dataset is written
in slices.

Found on the 2026-12-04 stall hunt.  Every ``analyze`` call with a file path
registered the file as a new dataset: pandas read it, wrote it out as JSON
lines, read that back and wrote Parquet.  On a 52 MB CSV that was 12 s per
call with the event loop stopped for up to 1.7 s at a time (the pandas calls
hold the GIL), eight of nine recorded pause bursts overlapped such calls, and
``~/.ziya/datasets`` held 9,133 copies of 1,514 files (one file 1,321 times).
"""
import os
import threading
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

from app.utils import dataset_store as ds  # noqa: E402
from app.utils.analytics import analyze as analyze_mod  # noqa: E402
from app.utils.analytics.analyze import run_analyze  # noqa: E402

ROWS = "host_id,n\na,1\nb,2\nc,3\n"
SQL = "SELECT sum(n) AS total FROM t"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    getattr(analyze_mod, "_INGESTED", {}).clear()
    return tmp_path


def _run(path: Path, conversation_id="conv-1", sql=SQL):
    out = run_analyze(sql=sql, inputs={"t": str(path)}, resolve_path=lambda p: Path(p),
                      conversation_id=conversation_id)
    assert not out.get("error"), out
    return out


def _file_datasets():
    return [d for d in ds.list_datasets() if (d.get("source") or {}).get("kind") == "file"]


def _total(out):
    return out["rows"][0]["total"]


def test_second_call_on_the_same_file_does_not_ingest_it_again(home):
    src = home / "calls.csv"
    src.write_text(ROWS)
    first, second = _run(src), _run(src)
    assert _total(first) == _total(second) == 6
    assert len(_file_datasets()) == 1                      # ingested once
    used = [i["id"] for i in second["lineage"]["inputs"]]
    assert used == [i["id"] for i in first["lineage"]["inputs"]] == [_file_datasets()[0]["id"]]
    # Each call still stores its own result.
    assert first["id"] != second["id"]


def test_a_changed_file_is_ingested_again_and_the_new_rows_are_used(home):
    src = home / "calls.csv"
    src.write_text(ROWS)
    assert _total(_run(src)) == 6
    src.write_text(ROWS + "d,10\n")
    os.utime(src, ns=(src.stat().st_atime_ns, src.stat().st_mtime_ns + 5_000_000_000))
    assert _total(_run(src)) == 16
    assert len(_file_datasets()) == 2


def test_another_conversation_gets_its_own_dataset(home):
    src = home / "calls.csv"
    src.write_text(ROWS)
    _run(src, conversation_id="conv-1")
    _run(src, conversation_id="conv-2")
    assert sorted(d["conversation_id"] for d in _file_datasets()) == ["conv-1", "conv-2"]


def test_a_dropped_dataset_is_not_reused(home):
    src = home / "calls.csv"
    src.write_text(ROWS)
    first = _run(src)
    assert ds.drop_dataset(first["lineage"]["inputs"][0]["id"])
    assert _total(_run(src)) == 6
    assert len(_file_datasets()) == 1                      # a fresh one, not the dropped id


def test_calls_arriving_together_ingest_the_file_once(home, monkeypatch):
    src = home / "calls.csv"
    src.write_text(ROWS)
    real = ds.register_dataset
    started = threading.Event()
    ingests = []

    def slow_register(**kwargs):
        ingests.append(kwargs.get("path"))
        started.set()
        threading.Event().wait(0.3)                        # the first ingest is still running
        return real(**kwargs)

    monkeypatch.setattr(ds, "register_dataset", slow_register)
    totals = []
    threads = [threading.Thread(target=lambda: totals.append(_total(_run(src)))) for _ in range(3)]
    [t.start() for t in threads]
    [t.join(30) for t in threads]
    assert totals == [6, 6, 6]
    assert len(ingests) == 1
    assert len(_file_datasets()) == 1


@pytest.mark.parametrize("rows", [0, 1, 7])
def test_sliced_write_is_byte_identical_to_one_write(home, monkeypatch, rows):
    import pandas as pd
    df = pd.DataFrame({
        "name": [f"caf\u00e9 \u2603 {i}" for i in range(rows)],
        "n": list(range(rows)),
        "when": pd.to_datetime(["2026-12-01T10:00:00"] * rows),
        "maybe": [None if i % 2 else 1.5 for i in range(rows)],
    }, index=[10 + i for i in range(rows)])
    whole = home / "whole.jsonl"
    df.to_json(whole, orient="records", lines=True, date_format="iso", force_ascii=False)
    monkeypatch.setattr(ds, "JSONL_WRITE_CHUNK_ROWS", 3)   # 7 rows -> three slices
    sliced = home / "sliced.jsonl"
    ds._write_jsonl(df, sliced)
    assert sliced.read_bytes() == whole.read_bytes()
    assert sliced.read_bytes().count(b"\n") == max(rows, 1)   # an empty frame is one newline


def test_register_dataframe_writes_through_the_sliced_writer(home, monkeypatch):
    """The JSON-lines writer is the fallback without DuckDB; with it a frame
    is written to Parquet directly (tests/test_dataset_exact_values.py)."""
    import pandas as pd
    monkeypatch.setattr(ds, "_duckdb_ready", lambda: False)
    monkeypatch.setattr(ds, "JSONL_WRITE_CHUNK_ROWS", 2)
    calls = []
    real = ds._write_jsonl
    monkeypatch.setattr(ds, "_write_jsonl", lambda df, path: (calls.append(len(df)), real(df, path))[1])
    out = ds.register_dataframe(pd.DataFrame({"a": [1, 2, 3, 4, 5]}), name="t", source={"kind": "records"})
    assert calls == [5]
    assert ds.read_rows(out["id"])["rows"] == [{"a": i} for i in (1, 2, 3, 4, 5)]
