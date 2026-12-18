"""The three commonest analyze failures in Task Card runs say what to do.

round1-usage.md §6.1: of 1,963 analyze failures, 768 were a DuckDB file
reader in the SQL, 426 an input with an unknown extension (.out) and 357 a
parser error at a keyword used as a name.  Each message now names the fix,
and each test follows the fix the message gives to a query that runs.
Replay against the logged failures: .ziya/data-reuse/round3-messages/.
"""
import json
import os
from pathlib import Path

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

from app.utils import dataset_store as ds  # noqa: E402
from app.utils.analytics.analyze import run_analyze  # noqa: E402
# keyword_hint is imported inside its test, so the rest collect against older code.
from app.utils.analytics.guard import SqlRejected, check_sql  # noqa: E402


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    return root


def _analyze(proj, sql, inputs=None):
    return run_analyze(sql=sql, inputs=inputs or {}, resolve_path=lambda p: Path(p),
                       project_root=str(proj), conversation_id="c-msg")


def _refusal(sql):
    with pytest.raises(SqlRejected) as e:
        check_sql(sql, ["t"])
    return str(e.value)


# ── 1. a file reader in the SQL ───────────────────────────────────────────

@pytest.mark.parametrize("fn", ["read_json_auto", "read_csv", "read_csv_auto", "read_parquet",
                                "parquet_scan", "read_json_objects"])
def test_a_reader_in_the_sql_is_refused_with_the_inputs_that_replace_it(fn):
    msg = _refusal(f"SELECT host, count(*) AS n FROM {fn}('/data/run 1/loss-bins.json') GROUP BY 1")
    assert f"Table function {fn!r} is not allowed" in msg
    assert 'inputs={"loss_bins": "/data/run 1/loss-bins.json"} and FROM loss_bins' in msg
    assert "dataset_register(path=..., format=" in msg


def test_the_readers_alias_is_kept_and_every_reader_gets_its_own_input():
    msg = _refusal("SELECT * FROM read_csv('/a/x.csv') AS bins JOIN read_csv('/b/x.csv') "
                   "USING (k) JOIN read_json_auto('/c/7days.json') USING (k)")
    assert ('inputs={"bins": "/a/x.csv", "x": "/b/x.csv", "t_7days": "/c/7days.json"} '
            'and FROM bins, x, t_7days') in msg


def test_a_glob_or_a_list_is_told_that_an_input_is_one_file():
    for sql in ("SELECT * FROM read_csv('/d/*.csv')", "SELECT * FROM read_csv(['/a.csv', '/b.csv'])"):
        assert "An input is one file" in _refusal(sql), sql
    assert "An input is one file" not in _refusal("SELECT * FROM read_csv('/d/a.csv')")


def test_a_reader_called_as_a_scalar_gets_the_same_fix():
    msg = _refusal("SELECT read_text('/etc/hosts')")
    assert msg.startswith("Function 'read_text' is not allowed: analyze does not read files")
    assert 'inputs={"hosts": "/etc/hosts"}' in msg


@pytest.mark.parametrize("sql,listed", [
    ("SELECT * FROM glob('*')", "range"),
    ("SELECT * FROM duckdb_settings()", "range"),
])
def test_other_refused_table_functions_keep_their_message(sql, listed):
    msg = _refusal(sql)
    assert "Use a registered input or one of:" in msg and listed in msg
    assert "inputs={" not in msg


def test_following_the_reader_refusal_runs_the_query(proj):
    data = proj / "bins.csv"
    data.write_text("host,loss\na,1\na,2\nb,5\n")
    refused = _analyze(proj, f"SELECT host, sum(loss) AS s FROM read_csv_auto('{data}') "
                             "GROUP BY host ORDER BY host")
    assert refused["error"] and refused["kind"] == "rejected"
    assert f'inputs={{"bins": "{data}"}} and FROM bins' in refused["message"]
    done = _analyze(proj, "SELECT host, sum(loss) AS s FROM bins GROUP BY host ORDER BY host",
                    {"bins": str(data)})
    assert done.get("rows") == [{"host": "a", "s": 3}, {"host": "b", "s": 5}], done


# ── 2. a keyword used as a name ───────────────────────────────────────────

@pytest.mark.parametrize("word", ["rows", "label", "hours", "any", "start", "day"])
def test_a_keyword_alias_without_as_names_the_keyword_and_the_fix(proj, word):
    did = ds.register_dataset(records=[{"a": 1}, {"a": 2}], project_root=str(proj))["id"]
    res = _analyze(proj, f"SELECT count(*) {word} FROM {did}")
    assert res["error"] and res["kind"] == "engine"
    msg = res["message"]
    assert f'syntax error at or near "{word}"' in msg          # DuckDB's own text is kept
    assert f'"{word}" is a keyword in DuckDB SQL' in msg
    assert f"count(*) AS {word}" in msg and f'"{word}"' in msg
    fixed = _analyze(proj, f"SELECT count(*) AS {word} FROM {did}")
    assert fixed.get("rows") == [{word: 2}], fixed


@pytest.mark.parametrize("bad,says,fixed", [
    ("SELECT a,, a FROM {t}", "two commas in a row", "SELECT a, a AS b FROM {t}"),
    ("SELECT , a FROM {t}", "a comma straight after SELECT", "SELECT a FROM {t}"),
    ("SELECT sum(a,) AS s FROM {t}", 'straight before this ")"', "SELECT sum(a) AS s FROM {t}"),
    ("SELECT a FROM {t} ORDER BY a, LIMIT 3", "straight before LIMIT", "SELECT a FROM {t} ORDER BY a LIMIT 3"),
    ("WITH x AS (SELECT a FROM {t}), SELECT a FROM x", "straight before SELECT",
     "WITH x AS (SELECT a FROM {t}) SELECT a FROM x"),
])
def test_a_stray_comma_is_named_and_removing_it_runs(proj, bad, says, fixed):
    did = ds.register_dataset(records=[{"a": 1}, {"a": 2}], project_root=str(proj))["id"]
    res = _analyze(proj, bad.format(t=did))
    # The refusal's own text is kept: DuckDB's, or the guard's when it parses first.
    assert res["error"] and ("syntax error" in res["message"]
                             or "could not be parsed" in res["message"]), res
    assert says in res["message"], res["message"]
    # After a comma the parser stops at a keyword; it is not a name to quote.
    assert "is a keyword" not in res["message"]
    assert _analyze(proj, fixed.format(t=did)).get("rows"), fixed


def test_commas_duckdb_accepts_and_commas_in_strings_get_no_comma_hint(proj):
    from app.utils.analytics.engine import comma_hint
    did = ds.register_dataset(records=[{"a": 1}], project_root=str(proj))["id"]
    # A trailing comma in a select list is not an error at all.
    assert _analyze(proj, f"SELECT a, FROM {did}").get("rows") == [{"a": 1}]
    near = 'Parser Error: syntax error at or near "{}"'
    assert comma_hint(near.format(","), "SELECT a,, b FROM t")                  # positive pair
    assert comma_hint(near.format("rows"), "SELECT ',,' x, count(*) rows FROM t") is None
    assert comma_hint(near.format(")"), "SELECT sum(a FROM t)") is None
    assert comma_hint("Binder Error: x", "SELECT a,, b FROM t") is None
    # The keyword hint still answers where no comma is involved.
    res = _analyze(proj, f"SELECT ',,' AS s, count(*) rows FROM {did}")
    assert '"rows" is a keyword' in res["message"]


def test_a_syntax_error_that_is_not_at_a_keyword_gets_no_hint(proj):
    did = ds.register_dataset(records=[{"a": 1}], project_root=str(proj))["id"]
    res = _analyze(proj, f"SELECT a,, a FROM {did}")
    assert res["error"] and "syntax error" in res["message"]
    assert "is a keyword" not in res["message"]
    from app.utils.analytics.engine import keyword_hint
    assert keyword_hint('Parser Error: syntax error at or near "rows"')        # positive pair
    assert keyword_hint('Parser Error: syntax error at or near "loss_pct"') is None
    assert keyword_hint("Binder Error: something else") is None


# ── 3. an unknown extension ───────────────────────────────────────────────

ROWS = [{"host": "a", "n": 1}, {"host": "b", "n": 2}]


def _jsonl(rows):
    return "".join(json.dumps(r) + "\n" for r in rows)


@pytest.mark.parametrize("content,fmt,looks", [
    (json.dumps(ROWS, indent=1) + "\n", "json", "a JSON array"),
    (_jsonl(ROWS), "jsonl", "JSON lines"),
    ("host,n\na,1\nb,2\n", "csv", "comma-separated text with 2 columns"),
    ("host\tn\na\t1\nb\t2\n", "tsv", "tab-separated text with 2 columns"),
])
def test_an_out_file_that_holds_rows_is_told_the_call_that_reads_it(proj, content, fmt, looks):
    p = proj / "result.out"
    p.write_text(content)
    res = _analyze(proj, "SELECT count(*) AS n FROM t", {"t": str(p)})
    msg = res["message"]
    assert res["error"] and msg.startswith("Input 't': Unsupported dataset file type '.out'")
    assert f"It looks like {looks}" in msg
    assert f"dataset_register(path='{p}', format='{fmt}')" in msg
    # The call the message gives, then the query: it reads the rows.
    did = ds.register_dataset(path=p, format=fmt, project_root=str(proj))["id"]
    done = _analyze(proj, f"SELECT sum(n) AS n FROM {did}")
    assert done.get("rows") == [{"n": 3}], done


def test_a_parquet_file_under_another_name_is_recognised(proj):
    import duckdb
    p = proj / "rows.out"
    duckdb.connect().execute(f"COPY (SELECT 1 AS n UNION ALL SELECT 2) TO '{p}' (FORMAT parquet)")
    msg = _analyze(proj, "SELECT * FROM t", {"t": str(p)})["message"]
    assert "It looks like a Parquet file" in msg and "format='parquet'" in msg


@pytest.mark.parametrize("content,looks", [
    ("\n[stderr]\nTraceback (most recent call last):\n  File \"x.py\"\n", "text that is not CSV"),
    ("{'count': 4297.0, 'mean': 1.5}\n", "text that is not CSV"),
    (json.dumps(ROWS, indent=1) + "\n... 2 rows total\n", "JSON followed by other text"),
    (json.dumps(ROWS) + "\n       28.03 real         0.07 user\n", "JSON followed by other text"),
    ("", "empty"),
])
def test_an_out_file_that_does_not_hold_one_table_names_no_format(proj, content, looks):
    # Each case is a real .out job output from the round-1 record (tracebacks,
    # a Python repr, JSON with `time` output or a row count after it).
    p = proj / "job.out"
    p.write_text(content)
    msg = _analyze(proj, "SELECT * FROM t", {"t": str(p)})["message"]
    assert "Unsupported dataset file type '.out'" in msg
    assert f"It looks like {looks}" in msg
    assert "format='" not in msg
    assert "Extensions read by name: .csv" in msg


# ── 4. mixed time zones on the copy route ─────────────────────────────────

def test_mixed_time_zones_parse_to_utc_without_a_warning(monkeypatch, proj):
    import warnings
    import pandas as pd
    monkeypatch.setattr(ds, "_duckdb_ready", lambda: False)      # the pandas route
    recs = [{"ts": "2026-01-01T00:00:00+02:00", "n": 1}, {"ts": "2026-01-02T00:00:00+05:00", "n": 2}]
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        out = ds.register_dataset(records=recs, project_root=str(proj))
    col = {c["name"]: c for c in out["columns"]}["ts"]
    assert col["vega_type"] == "temporal" and "UTC" in col["dtype"], col
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        parsed = ds._to_datetime_mixed(pd.Series([r["ts"] for r in recs]))
    assert list(parsed) == [pd.Timestamp("2025-12-31T22:00Z"), pd.Timestamp("2026-01-01T19:00Z")]


@pytest.mark.parametrize("values", [
    ["2026-01-01 00:00", "2026-01-02 03:00"],
    ["2026-01-01T00:00+02:00", "2026-01-02T00:00+02:00"],
    ["2026-01-01T00:00Z", "nope", "2026-01-02T00:00Z"],
])
def test_a_single_zone_parses_exactly_as_before(values):
    import warnings
    import pandas as pd
    want = pd.to_datetime(pd.Series(values), errors="coerce", format="mixed")
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        got = ds._to_datetime_mixed(pd.Series(values))
    pd.testing.assert_series_equal(got, want)


def test_a_later_pandas_that_raises_on_mixed_zones_falls_back_and_other_errors_propagate(monkeypatch):
    # pandas 3 raises where 2.x warns; that error, and only that one, means utc=True.
    import pandas as pd
    calls = []

    def fake(values, **kw):
        calls.append(kw.get("utc", False))
        if not kw.get("utc"):
            raise ValueError(raised[0])
        return "utc-parse"

    monkeypatch.setattr(pd, "to_datetime", fake)
    raised = ["Mixed timezones detected. Pass utc=True in to_datetime"]
    assert ds._to_datetime_mixed(["x"]) == "utc-parse" and calls == [False, True]
    raised[0], calls[:] = "Unknown datetime string format", []
    with pytest.raises(ValueError, match="Unknown datetime"):
        ds._to_datetime_mixed(["x"])
    assert calls == [False]


# ── 4. one call for a file whose extension does not say its format ────────

def test_an_input_with_a_format_reads_an_out_file_in_one_call(proj):
    out = proj / "result.out"
    out.write_text("door,n\nd1,3\nd2,5\n")
    refused = _analyze(proj, "SELECT sum(n) AS n FROM t", {"t": str(out)})
    assert refused.get("error"), refused
    # The refusal gives the one-call form, and following it runs the query.
    assert json.dumps({"path": str(out), "format": "csv"}) in refused["message"], refused["message"]
    got = _analyze(proj, "SELECT sum(n) AS n FROM t", {"t": {"path": str(out), "format": "csv"}})
    assert got.get("rows") == [{"n": 8}], got
    # Read in place, as a .csv would be: asked again, it is the same dataset.
    (src,) = got["lineage"]["inputs"]
    again = _analyze(proj, "SELECT count(*) AS c FROM t", {"t": {"path": str(out), "format": "csv"}})
    assert again["lineage"]["inputs"][0]["id"] == src["id"] and again["rows"] == [{"c": 2}]


@pytest.mark.parametrize("bad", [
    {"path": "x.out"}, {"path": "x.out", "format": "xml"}, {"format": "csv"},
    {"path": "x.out", "format": "csv", "sheet": "a"},
])
def test_a_malformed_object_input_says_what_an_input_is(proj, bad):
    r = _analyze(proj, "SELECT 1 FROM t", {"t": bad})
    assert r.get("error") and '{"path": ..., "format": ...}' in r["message"], r


def test_a_format_on_something_that_is_not_a_path_is_refused(proj):
    did = ds.register_dataset(records=[{"a": 1}], project_root=str(proj))["id"]
    r = _analyze(proj, "SELECT a FROM t", {"t": {"path": did, "format": "csv"}})
    assert r.get("error") and "format is for a file path" in r["message"], r
    assert _analyze(proj, "SELECT a FROM t", {"t": did})["rows"] == [{"a": 1}]


# ── 5. a binder error that is a type the query did not expect ─────────────

@pytest.mark.parametrize("sql,fix", [
    ("SELECT sum(usd) AS s FROM t", "SELECT sum(TRY_CAST(usd AS DOUBLE)) AS s FROM t"),
    ("SELECT count(*) AS s FROM t WHERE usd > 1", "SELECT count(*) AS s FROM t WHERE TRY_CAST(usd AS DOUBLE) > 1"),
    ("SELECT count(*) AS s FROM t WHERE day LIKE '2026-01%'",
     "SELECT count(*) AS s FROM t WHERE strftime(day, '%Y-%m') = '2026-01'"),
    ("SELECT substr(day, 1, 7) AS s FROM t", "SELECT substr(CAST(day AS VARCHAR), 1, 7) AS s FROM t"),
])
def test_a_type_binder_error_names_the_cast_and_the_cast_runs(proj, sql, fix):
    f = proj / "p.csv"
    f.write_text('usd,day\n"1.5x",2026-01-02\n"2.5",2026-01-03\n')
    r = _analyze(proj, sql, {"t": str(f)})
    assert r.get("error"), r
    hint = "TRY_CAST(col AS DOUBLE)" if "usd" in sql else "CAST(col AS VARCHAR)"
    assert hint in r["message"], r["message"]
    assert r["columns"]["t"] == {"usd": "VARCHAR", "day": "DATE"}       # the types are still listed
    done = _analyze(proj, fix, {"t": str(f)})
    assert not done.get("error") and done["rows"], done


def test_other_binder_errors_get_no_cast_hint(proj):
    from app.utils.analytics.engine import binder_hint
    f = proj / "p.csv"
    f.write_text("usd,day\n1.5,2026-01-02\n")
    r = _analyze(proj, "SELECT nope FROM t", {"t": str(f)})
    assert r.get("error") and "TRY_CAST" not in r["message"] and "CAST(col" not in r["message"], r
    assert binder_hint('Binder Error: Referenced column "nope" not found in FROM clause!') is None
    assert binder_hint("Binder Error: No function matches the given name and argument types "
                       "'substr(VARCHAR, VARCHAR)'.") is None            # text into a text function

