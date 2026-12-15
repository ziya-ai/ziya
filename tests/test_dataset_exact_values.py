"""One reader, and no value changed on the way in (design/dataset-reuse.md §4, §13;
round-2 integration review F2, F3).

Before: a file registered or passed to ``analyze`` was read by pandas and
stored through ``to_json`` (10 decimal places), so ``1.5e-11`` became 0.0,
microseconds were dropped, 19-digit ids became floats and ``007`` became 7;
an ``analyze`` result took the same route.  Now a file DuckDB reads is read
where it lies, with types from the whole file, and every copy (inline rows,
CSV text, a JSON document, an ``analyze`` result) is written to Parquet by
DuckDB.  Each test checks a value as the model sees it: in the rows the tool
returns.
"""
import json
from pathlib import Path

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")
pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from app.utils import dataset_store as ds  # noqa: E402
from app.utils import dataset_io  # noqa: E402
from app.utils.analytics.analyze import run_analyze  # noqa: E402

BIG = 4710372760000000123            # a 19-digit hash: not a float


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    from app.utils import dataset_catalog
    dataset_catalog._reset_for_tests()
    r = tmp_path / "proj"
    r.mkdir()
    yield r
    dataset_catalog._reset_for_tests()


def _analyze(root, sql, inputs=None):
    return run_analyze(sql=sql, inputs=inputs or {}, resolve_path=lambda p: Path(root) / p,
                       project_root=str(root))


# ── analyze results ───────────────────────────────────────────────────────

def test_an_analyze_result_keeps_every_digit(root):
    out = _analyze(root, "SELECT 1.5e-11 AS tiny, 0.8453038674033149 AS f, "
                         "TIMESTAMP '2026-01-01 00:00:00.123456' AS t, "
                         f"{BIG} AS h, sum(x) AS s FROM (VALUES ({BIG}), (1)) v(x)")
    assert not out.get("error"), out
    (row,) = out["rows"]
    assert row["tiny"] == 1.5e-11 and row["f"] == 0.8453038674033149
    assert row["t"].startswith("2026-01-01T00:00:00.123456")
    assert row["h"] == BIG and row["s"] == BIG + 1
    # sum() of integers is HUGEINT, which DuckDB's Parquet writer stores as a
    # DOUBLE; it is stored as BIGINT when it fits.
    types = {c["name"]: c["type"] for c in out["columns"]}
    assert types["s"] == "BIGINT" and types["h"] == "BIGINT" and types["tiny"] == "DOUBLE"


def test_a_sum_too_large_for_bigint_is_a_decimal_not_a_double(root):
    out = _analyze(root, f"SELECT sum(x) AS s FROM (VALUES ({BIG}), ({BIG})) v(x)")
    assert not out.get("error"), out
    assert {c["name"]: c["type"] for c in out["columns"]}["s"].startswith("DECIMAL(38")
    assert int(float(out["rows"][0]["s"])) // 10 ** 3 == (2 * BIG) // 10 ** 3


def test_a_result_with_two_columns_of_one_name_is_still_refused(root):
    out = _analyze(root, "SELECT 1 AS a, 2 AS a")
    assert out.get("error") and out["kind"] == "duplicate_output_column", out


# ── copies: inline rows and CSV text ──────────────────────────────────────

def test_inline_rows_keep_their_values_and_text_ids(root):
    d = ds.register_dataset(records=[{"h": BIG, "x": 1.5e-11, "s": "007"},
                                     {"h": 1, "x": 2.0, "s": 5}], project_root=str(root))
    rows = ds.read_rows(d["id"])["rows"]
    assert rows == [{"h": BIG, "x": 1.5e-11, "s": "007"}, {"h": 1, "x": 2.0, "s": "5"}]
    assert not (ds.store_root() / d["id"] / "data.jsonl").exists()          # no JSON hop


def test_csv_text_is_read_like_a_csv_file(root):
    d = ds.register_dataset(csv_text="id;n\n007;1\n012;2\n", project_root=str(root))
    assert ds.read_rows(d["id"])["rows"] == [{"id": "007", "n": 1}, {"id": "012", "n": 2}]


def test_the_copy_route_without_duckdb_is_the_old_one(root, monkeypatch):
    """Positive control for the two above: the pandas fallback still turns
    '007' into 7, which is why the DuckDB route exists."""
    monkeypatch.setattr(ds, "_duckdb_ready", lambda: False)
    d = ds.register_dataset(csv_text="id;n\n007;1\n", project_root=str(root))
    assert ds.read_rows(d["id"])["rows"][0]["id"] == 7


# ── files read in place ───────────────────────────────────────────────────

def test_a_jsonl_file_keeps_19_digit_ids_and_text_ids(root):
    (root / "h.jsonl").write_text(json.dumps({"hash": BIG, "id": "007"}) + "\n")
    out = _analyze(root, "SELECT hash, id FROM t", {"t": "h.jsonl"})
    assert out.get("rows") == [{"hash": BIG, "id": "007"}], out


def test_a_json_column_of_scalars_is_text_so_like_matches(root):
    # A value that is a number in one row and a string in another: DuckDB
    # types the column JSON, whose text keeps the quotes, and LIKE '2026-1%'
    # silently matched nothing (1,129 rows before, 0 in place, on a real file).
    rows = [{"v": "2026-10-01"}, {"v": 5}, {"v": "2026-11-02"}]
    (root / "m.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = _analyze(root, "SELECT count(*) AS n FROM t WHERE v LIKE '2026-1%'", {"t": "m.jsonl"})
    assert out.get("rows") == [{"n": 2}], out
    ref = ds.load_meta(out["lineage"]["inputs"][0]["id"])
    assert {c["name"]: c["type"] for c in ref["columns"]}["v"] == "VARCHAR"


def test_a_json_column_holding_only_objects_and_arrays_stays_json(root):
    rows = [{"v": {"k": 1}}, {"v": [1, 2]}, {"v": None}]
    (root / "o.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = _analyze(root, "SELECT count(*) FILTER (WHERE json_type(v) = 'OBJECT') AS n, "
                         "max(v->>'k') AS k FROM t", {"t": "o.jsonl"})
    assert out.get("rows") == [{"n": 1, "k": "1"}], out
    ref = ds.load_meta(out["lineage"]["inputs"][0]["id"])
    assert {c["name"]: c["type"] for c in ref["columns"]}["v"] == "JSON"


def test_a_json_column_mixing_objects_and_strings_is_text(root):
    # Real shape (netrel-daily evidence.jsonl, source_max_ts: 1,930 strings,
    # 134 numbers, 71 objects).  Kept as JSON because of the objects, every
    # string carried its quotes: LIKE '2026-1%' matched 0 rows where the
    # pandas route matched 1,129, substr/length counted the quotes, and
    # nothing said so.  As text the strings read as written and the objects
    # are their JSON text, which TRY_CAST(v AS JSON)->>'a' reads (the form
    # the analyze description gives).
    rows = [{"v": "2026-10-26T05:59:59Z"}, {"v": "2026-11-02T00:00:00Z"},
            {"v": {"a": "x"}}, {"v": 1792994399993}, {"v": None}]
    (root / "mx.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    out = _analyze(root, "SELECT count(*) FILTER (WHERE v LIKE '2026-1%') AS n, "
                         "max(length(v)) FILTER (WHERE v LIKE '2026%') AS len, "
                         "max(TRY_CAST(v AS JSON)->>'a') AS a FROM t",
                   {"t": "mx.jsonl"})
    assert out.get("rows") == [{"n": 2, "len": 20, "a": "x"}], out
    ref = ds.load_meta(out["lineage"]["inputs"][0]["id"])
    assert {c["name"]: c["type"] for c in ref["columns"]}["v"] == "VARCHAR"


def test_text_compared_with_a_number_rounds_as_the_analyze_description_says(root):
    # The one silent difference left on the real files (pricelist.jsonl,
    # usd = 1: 137 by the pandas route, 1,223 in place) is DuckDB's implicit
    # cast, not the reader: prices written as JSON strings stay text.  This
    # pins the behaviour the description warns about, and the description.
    from app.mcp.tools.dataset_tools import AnalyzeTool
    rows = [{"usd": "0.5"}, {"usd": "1.49"}, {"usd": "1"}, {"usd": "2"}]
    (root / "p.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    eq = _analyze(root, "SELECT count(*) AS n FROM t WHERE usd = 1", {"t": "p.jsonl"})
    assert eq.get("rows") == [{"n": 3}], eq                  # 0.5, 1.49 and 1: no error
    gt = _analyze(root, "SELECT count(*) AS n FROM t WHERE usd > 0", {"t": "p.jsonl"})
    assert gt.get("error") and gt.get("kind") == "binder", gt
    ok = _analyze(root, "SELECT count(*) AS n FROM t WHERE TRY_CAST(usd AS DOUBLE) = 1",
                  {"t": "p.jsonl"})
    assert ok.get("rows") == [{"n": 1}], ok
    desc = AnalyzeTool().description
    assert "'1.49' = 1 is true" in desc and "< and > refuse" in desc
    assert "TRY_CAST(col AS DOUBLE)" in desc and "TRY_CAST(col AS JSON)->>'key'" in desc


def test_zoned_times_are_utc_timestamps_in_every_format(root):
    (root / "z.csv").write_text("e,ts\na,2026-01-01T05:00:00+02:00\n")
    (root / "z.jsonl").write_text(json.dumps({"e": "a", "ts": "2026-01-01T05:00:00+02:00"}) + "\n")
    pd.DataFrame({"e": ["a"], "ts": pd.to_datetime(["2026-01-01T05:00:00+02:00"])}).to_parquet(
        root / "z.parquet", index=False)
    for name in ("z.csv", "z.jsonl", "z.parquet"):
        out = _analyze(root, "SELECT typeof(ts) AS ty, ts FROM t", {"t": name})
        assert out.get("rows") == [{"ty": "TIMESTAMP", "ts": "2026-01-01T03:00:00"}], (name, out)


def test_zoned_times_from_two_formats_join_as_one_type_family(root):
    # interval_join refuses two type families; a zoned CSV and a JSONL file
    # used to be TIMESTAMP WITH TIME ZONE and TIMESTAMP.
    (root / "p.csv").write_text("e,ts\na,2026-01-01T05:30:00+02:00\n")
    (root / "iv.jsonl").write_text(json.dumps(
        {"e": "a", "s": "2026-01-01T03:00:00Z", "x": "2026-01-01T04:00:00Z", "leg": "L1"}) + "\n")
    out = _analyze(root, "SELECT iv.leg AS leg FROM interval_join(p, i, 'e', 'ts', 's', 'x')",
                   {"p": "p.csv", "i": "iv.jsonl"})
    assert out.get("rows") == [{"leg": "L1"}], out


def test_the_lenient_read_is_kept_only_with_the_real_header(root):
    con = dataset_io.connect()
    try:
        (root / "ok.csv").write_bytes(b"# generated\nid,v\r\n1,2\r\n")
        dataset_io._check_lenient_header(con, root / "ok.csv", "csv", ["id", "v"])      # passes
        with pytest.raises(dataset_io.DatasetIOError) as e:
            dataset_io._check_lenient_header(con, root / "ok.csv", "csv", ["column0", "column1"])
    finally:
        con.close()
    assert e.value.code == "unreadable_file" and "line endings uniform" in str(e.value)


def test_a_file_used_many_times_is_read_once(root, monkeypatch):
    (root / "big.csv").write_text("a,b\n" + "".join(f"{i},{i}\n" for i in range(100)))
    from app.utils import dataset_refs as R
    reads = []
    real = R.read_facts
    monkeypatch.setattr(R, "read_facts", lambda *a, **k: (reads.append(1), real(*a, **k))[1])
    ids = {(_analyze(root, "SELECT count(*) AS n FROM t", {"t": "big.csv"})
            ["lineage"]["inputs"][0]["id"]) for _ in range(5)}
    assert len(ids) == 1 and len(reads) == 1
    (root / "big.csv").write_text("a,b\n1,1\n")                    # changed: read again
    out = _analyze(root, "SELECT count(*) AS n FROM t", {"t": "big.csv"})
    assert out["rows"] == [{"n": 1}] and len(reads) == 2


def test_distinct_values_of_a_file_read_in_place(root):
    (root / "e.csv").write_text("host\n" + "".join(f"h{i % 7}\n" for i in range(5000)))
    d = ds.register_dataset(path=root / "e.csv", project_root=str(root))
    assert sorted(ds.distinct_values(d["id"], "host")) == [f"h{i}" for i in range(7)]
    with pytest.raises(ds.DatasetError):
        ds.distinct_values(d["id"], "nope")
