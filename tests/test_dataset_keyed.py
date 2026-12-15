"""Keyed datasets (design/dataset-reuse.md §5, §7, §8; request v3 tests T4 to T8).

Asserted on what a writer and a reader see: the append reply, ``missing``,
the rows ``analyze`` reads back, and the files on disk.  Every reply is
checked for ``rows_in = rows_added + rows_replaced + rows_unchanged``.
"""
import datetime as dt
import json
import threading

import pytest

pd = pytest.importorskip("pandas")
pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

from app.utils import dataset_catalog, dataset_keyed as K, dataset_store as ds  # noqa: E402

DEF = dict(key=["e", "ts"], time_col="ts", entity_col="e")


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    dataset_catalog._reset_for_tests()
    r = tmp_path / "proj"
    r.mkdir()
    yield r
    dataset_catalog._reset_for_tests()


def rows(day, ents, v=1, hours=(0, 6, 12)):
    return [{"ts": f"{day}T{h:02d}:00:00Z", "e": e, "v": v} for e in ents for h in hours]


def cov(t0, t1, ents, **kw):
    return {"t0": t0, "t1": t1, "entities": ents, **kw}


def ap(root, name="t", **kw):
    r = K.append(str(root), name, **kw)
    assert r["rows_in"] == r["rows_added"] + r["rows_replaced"] + r["rows_unchanged"], r
    return r


def stored(root, name="t"):
    m = K.find(str(root), name)
    cols, out = K.read_rows(m, limit=100000)
    return sorted((r["e"], r["ts"], r.get("v")) for r in out)


def refused(code, fn, *a, **kw):
    with pytest.raises(K.KeyedError) as e:
        fn(*a, **kw)
    assert e.value.code == code, (e.value.code, str(e.value))
    return e.value


# ── create, append, the same file again (T4) ──────────────────────────────

def test_same_batch_twice_changes_nothing(root):
    first = ap(root, records=rows("2026-01-01", ["e1", "e2"]),
               cover=cov("2026-01-01", "2026-01-02", ["e1", "e2"]), **DEF)
    assert first["created"] and first["rows_added"] == 6 and first["row_count"] == 6
    again = ap(root, records=rows("2026-01-01", ["e1", "e2"]),
               cover=cov("2026-01-01", "2026-01-02", ["e1", "e2"]), **DEF)
    assert again["created"] is False and again["changed"] is False
    assert (again["rows_added"], again["rows_replaced"], again["rows_unchanged"]) == (0, 0, 6)
    assert again["commit"] == first["commit"] == 1


def test_a_changed_value_replaces_its_row_by_key(root):
    ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-02", ["e1"]), **DEF)
    b = rows("2026-01-01", ["e1"])
    b[1]["v"] = 9
    r = ap(root, records=b, cover=cov("2026-01-01", "2026-01-02", ["e1"]))
    assert (r["rows_added"], r["rows_replaced"], r["rows_unchanged"]) == (0, 1, 2)
    assert ("e1", "2026-01-01T06:00:00Z", 9) in stored(root)


# ── covers and missing (T5, T6, T7) ───────────────────────────────────────

def test_missing_groups_windows_under_entity_lists(root):
    ap(root, records=rows("2026-01-01", ["e1", "e2"]),
       cover=cov("2026-01-01", "2026-01-02", ["e1", "e2"]), **DEF)
    m = K.missing(str(root), "t", "2026-01-01", "2026-01-03", ["e1", "e2", "e3"])
    assert m["known"] is True
    got = {tuple(g["entities"]): g["windows"] for g in m["missing"]}
    assert got == {("e1", "e2"): [["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]],
                   ("e3",): [["2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z"]]}
    assert 0 < m["covered_fraction"] < 1


def test_missing_for_an_unknown_name_is_the_whole_request(root):
    m = K.missing(str(root), "nothing_here", "2026-01-01", "2026-01-02", ["a"])
    assert m["known"] is False
    assert m["missing"] == [{"entities": ["a"], "windows": [["2026-01-01T00:00:00Z",
                                                            "2026-01-02T00:00:00Z"]]}]


@pytest.mark.parametrize("batch", ["none", "zero_bytes", "header_only", "empty_list", "zero_row_parquet"])
def test_a_cover_with_no_rows_counts(root, tmp_path, batch):
    ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-02", ["e1"]), **DEF)
    kw = {}
    if batch == "zero_bytes":
        (root / "b.csv").write_bytes(b"")
        kw["path"] = str(root / "b.csv")
    elif batch == "header_only":
        (root / "b.csv").write_text("ts,e,v\n")
        kw["path"] = str(root / "b.csv")
    elif batch == "empty_list":
        kw["records"] = []
    elif batch == "zero_row_parquet":
        pd.DataFrame({"ts": pd.Series([], dtype="datetime64[ns]"), "e": pd.Series([], dtype=str),
                      "v": pd.Series([], dtype="int64")}).to_parquet(root / "b.parquet")
        kw["path"] = str(root / "b.parquet")
    r = ap(root, cover=cov("2026-01-02", "2026-01-03", ["e9"]), **kw)
    assert r["rows_in"] == 0 and r["changed"] is True
    assert K.missing(str(root), "t", "2026-01-02", "2026-01-03", ["e9"])["missing"] == []
    assert len(stored(root)) == 3                       # nothing removed


def test_a_batch_with_other_entities_rows_stores_them_outside_the_cover(root):
    ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-02", ["e1"]), **DEF)
    r = ap(root, records=rows("2026-01-02", ["e1", "e7"]), cover=cov("2026-01-02", "2026-01-03", ["e1"]))
    assert r["rows_outside_cover"] == 3 and r["rows_added"] == 6
    assert K.missing(str(root), "t", "2026-01-02", "2026-01-03", ["e7"])["covered"] == []


def test_provisional_then_final(root):
    ap(root, records=rows("2026-01-02", ["e1"], v=1),
       cover=cov("2026-01-02", "2026-01-03", ["e1"], provisional=True), **DEF)
    m = K.missing(str(root), "t", "2026-01-02", "2026-01-03", ["e1"])
    assert m["missing"] and m["provisional"]
    r = ap(root, records=rows("2026-01-02", ["e1"], v=2),
           cover=cov("2026-01-02", "2026-01-03", ["e1"], provisional=False))
    assert r["rows_replaced"] == 3 and r["row_count"] == 3
    assert {v for _e, _t, v in stored(root)} == {2}
    assert K.missing(str(root), "t", "2026-01-02", "2026-01-03", ["e1"])["missing"] == []


def test_final_then_provisional_makes_the_window_missing_again(root):
    ap(root, records=rows("2026-01-02", ["e1"]), cover=cov("2026-01-02", "2026-01-03", ["e1"]), **DEF)
    assert K.missing(str(root), "t", "2026-01-02", "2026-01-03", ["e1"])["missing"] == []
    ap(root, records=rows("2026-01-02", ["e1"]),
       cover=cov("2026-01-02", "2026-01-03", ["e1"], provisional=True))
    assert K.missing(str(root), "t", "2026-01-02", "2026-01-03", ["e1"])["missing"]
    # ... and provisional then final with unchanged rows becomes final.
    r = ap(root, records=rows("2026-01-02", ["e1"]), cover=cov("2026-01-02", "2026-01-03", ["e1"]))
    assert r["rows_unchanged"] == 3 and r["changed"] is True
    assert K.missing(str(root), "t", "2026-01-02", "2026-01-03", ["e1"])["missing"] == []


def test_a_window_ending_in_the_future(root):
    tomorrow = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=2)).date().isoformat()
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    r = ap(root, records=[{"ts": f"{today}T00:00:00Z", "e": "e1", "v": 1}],
           cover=cov(today, tomorrow, ["e1"]), **DEF)
    assert r["covers"][0]["provisional"] is True and "provisional_reason" in r["covers"][0]
    r = ap(root, records=[{"ts": f"{today}T00:00:00Z", "e": "e1", "v": 1}],
           cover=cov(today, tomorrow, ["e1"], provisional=False))
    assert r["covers"][0]["provisional"] is False                 # said outright: honoured


# ── guards ────────────────────────────────────────────────────────────────

def test_one_row_fewer_on_a_refetch_with_a_cover_is_removed_and_counted(root):
    ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-02", ["e1"]), **DEF)
    r = ap(root, records=rows("2026-01-01", ["e1"])[:2], cover=cov("2026-01-01", "2026-01-02", ["e1"]))
    assert r["rows_removed"] == 1 and r["row_count"] == 2


def test_an_empty_refetch_over_stored_rows_is_refused_unless_remove_absent(root):
    ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-02", ["e1"]), **DEF)
    e = refused("cover_would_remove", K.append, str(root), "t", records=[],
                cover=cov("2026-01-01", "2026-01-02", ["e1"]))
    assert e.status == 409 and "remove_absent" in str(e) and "Narrow the cover" in str(e)
    assert e.details["cells"] == [{"partition": "2026-01-01", "stored_rows": 3, "entity": "e1"}]
    # The refusal names the place; sending that back is the override.
    place = e.details["remove_absent"]
    assert place == [{"t0": "2026-01-01T00:00:00Z", "t1": "2026-01-02T00:00:00Z", "entities": ["e1"]}]
    assert len(stored(root)) == 3
    r = ap(root, records=[], cover=cov("2026-01-01", "2026-01-02", ["e1"]), remove_absent=place)
    assert r["rows_removed"] == 3 and r["row_count"] == 0
    assert K.missing(str(root), "t", "2026-01-01", "2026-01-02", ["e1"])["missing"] == []


# ── remove_absent names the place; it is not a flag ───────────────────────
# Round 3 (.ziya/data-reuse/round3): one model set remove_absent: true on
# every append, and a script that covered every door of a day while fetching
# some of them then deleted the held rows of the doors it had not fetched.

DAY2 = ("2026-01-02", "2026-01-03")


def _doors(root):
    """d1 and d2 held for two days, d3 for the first only."""
    ap(root, records=rows("2026-01-01", ["d1", "d2", "d3"]) + rows("2026-01-02", ["d1", "d2"]),
       cover=[cov("2026-01-01", "2026-01-02", ["d1", "d2", "d3"]), cov(*DAY2, ["d1", "d2"])], **DEF)
    return stored(root)


def test_remove_absent_true_is_refused_and_nothing_is_removed(root):
    before = _doors(root)
    e = refused("bad_remove_absent", K.append, str(root), "t", records=rows("2026-01-02", ["d3"]),
                cover=cov(*DAY2, ["d1", "d2", "d3"]), remove_absent=True)
    assert e.status == 400 and "{t0, t1, entities}" in str(e)
    assert stored(root) == before
    # false and nothing at all are the same: no place named.
    r = ap(root, records=rows("2026-01-02", ["d3"]), cover=cov(*DAY2, ["d3"]), remove_absent=False)
    assert r["rows_added"] == 3 and r["rows_removed"] == 0


def test_a_wide_cover_cannot_delete_unfetched_entities_by_repeating_the_cover(root):
    before = _doors(root)
    wide = cov(*DAY2, ["d1", "d2", "d3"])              # fetched d3 only
    e = refused("bad_remove_absent", K.append, str(root), "t", records=rows("2026-01-02", ["d3"]),
                cover=wide, remove_absent=wide)
    assert "this batch has 3 row(s)" in str(e)
    assert stored(root) == before


def test_naming_one_place_leaves_the_guard_on_for_the_others(root):
    before = _doors(root)
    e = refused("cover_would_remove", K.append, str(root), "t", records=rows("2026-01-02", ["d3"]),
                cover=cov(*DAY2, ["d1", "d2", "d3"]), remove_absent=cov(*DAY2, ["d1"]))
    assert [c["entity"] for c in e.details["cells"]] == ["d2"]
    assert e.details["remove_absent"] == [
        {"t0": "2026-01-02T00:00:00Z", "t1": "2026-01-03T00:00:00Z", "entities": ["d2"]}]
    assert stored(root) == before


def test_only_the_named_place_is_removed(root):
    before = _doors(root)
    # d2 really returned nothing on day 2; d1 was fetched again and is unchanged.
    r = ap(root, records=rows("2026-01-02", ["d1"]), cover=cov(*DAY2, ["d1", "d2"]),
           remove_absent=cov(*DAY2, ["d2"]))
    assert r["rows_removed"] == 3 and r["rows_unchanged"] == 3
    gone = [x for x in before if x[0] == "d2" and x[1].startswith("2026-01-02")]
    assert len(gone) == 3 and stored(root) == [x for x in before if x not in gone]
    # Day 1 of d2 is outside the cover and stays.
    assert [x for x in stored(root) if x[0] == "d2"] == [x for x in before if x[0] == "d2"
                                                         and x[1].startswith("2026-01-01")]


def test_remove_absent_outside_every_cover_removes_nothing(root):
    before = _doors(root)
    r = ap(root, records=rows("2026-01-02", ["d3"]), cover=cov(*DAY2, ["d3"]),
           remove_absent=cov("2026-01-01", "2026-01-02", ["d1"]))
    assert r["rows_removed"] == 0 and r["rows_added"] == 3
    assert [x for x in stored(root) if x[0] != "d3" or not x[1].startswith("2026-01-02")] == before


def test_a_malformed_remove_absent_says_it_has_the_shape_of_a_cover(root):
    _doors(root)
    e = refused("bad_remove_absent", K.append, str(root), "t", records=[],
                cover=cov(*DAY2, ["d1"]), remove_absent={"entities": ["d1"]})
    assert "shape of a cover" in str(e) and "t0 and t1" in str(e)


def test_the_suggested_place_spans_the_covers_on_an_unpartitioned_dataset(root):
    # time_col outside the key: one partition, so the place is the covers' span.
    recs = [{"id": i, "e": e, "ts": f"2026-01-0{d}T00:00:00Z"} for i, (e, d) in
            enumerate([("a", 1), ("a", 2), ("b", 1), ("b", 2)])]
    ap(root, "ev", records=recs, cover=cov("2026-01-01", "2026-01-03", ["a", "b"]),
       key=["id", "e"], time_col="ts", entity_col="e")
    e = refused("cover_would_remove", K.append, str(root), "ev", records=recs[:2],
                cover=cov("2026-01-01", "2026-01-03", ["a", "b"]))
    place = e.details["remove_absent"]
    assert place == [{"t0": "2026-01-01T00:00:00Z", "t1": "2026-01-03T00:00:00Z", "entities": ["b"]}]
    r = ap(root, "ev", records=recs[:2], cover=cov("2026-01-01", "2026-01-03", ["a", "b"]),
           remove_absent=place)
    assert r["rows_removed"] == 2 and r["row_count"] == 2


def test_month_and_year_partitions_give_their_own_window():
    d = {"partition": "utc_month"}
    assert [K.dc.format_time(x) for x in K._part_window(d, "2026-12", [])] == \
        ["2026-12-01T00:00:00Z", "2027-01-01T00:00:00Z"]
    d = {"partition": "utc_year"}
    assert [K.dc.format_time(x) for x in K._part_window(d, "2026", [])] == \
        ["2026-01-01T00:00:00Z", "2027-01-01T00:00:00Z"]


def test_a_cover_wider_than_the_batch_is_refused_and_changes_nothing(root):
    ap(root, records=rows("2026-01-01", ["e1", "e2"]) + rows("2026-01-02", ["e1", "e2"]),
       cover=cov("2026-01-01", "2026-01-03", ["e1", "e2"]), **DEF)
    before = stored(root)
    commit = K.find(str(root), "t")["commit"]
    e = refused("cover_would_remove", K.append, str(root), "t", records=rows("2026-01-02", ["e1"]),
                cover=cov("2026-01-01", "2026-01-03", ["e1", "e2"]))
    assert "Narrow the cover to what this request fetched" in str(e)
    assert stored(root) == before and K.find(str(root), "t")["commit"] == commit


def test_a_coverless_write_under_a_final_cover_is_refused_and_elsewhere_stored(root):
    ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-02", ["e1"]), **DEF)
    e = refused("conflicts_with_cover", K.append, str(root), "t",
                records=[{"ts": "2026-01-01T03:00:00Z", "e": "e1", "v": 5}])
    assert "Send a cover for what you fetched" in str(e)
    r = ap(root, records=[{"ts": "2026-01-05T03:00:00Z", "e": "e1", "v": 5},
                          {"ts": "2026-01-01T03:00:00Z", "e": "e2", "v": 5}])
    assert r["rows_added"] == 2 and r["rows_outside_cover"] == 2
    # An unchanged row under the final cover is not a conflict.
    r = ap(root, records=rows("2026-01-01", ["e1"])[:1])
    assert r["rows_unchanged"] == 1 and r["changed"] is False


def test_a_row_at_exactly_t1_is_stored_not_covered_and_counted(root):
    r = ap(root, records=rows("2026-01-01", ["e1"]) + [{"ts": "2026-01-02T00:00:00Z", "e": "e1", "v": 1}],
           cover=cov("2026-01-01", "2026-01-02", ["e1"]), **DEF)
    assert r["rows_outside_cover"] == 1 and r["row_count"] == 4 and "[t0, t1)" in r["note"]
    assert K.missing(str(root), "t", "2026-01-02", "2026-01-03", ["e1"])["covered"] == []


def test_a_second_dataset_beside_a_covering_one_is_refused(root):
    ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-03", ["e1"]),
       label="t.minute", **DEF)
    # Disjoint entities, same key, columns and window: still the same table.
    e = refused("similar_dataset", K.append, str(root), "t_other", records=rows("2026-01-01", ["e5"]),
                cover=cov("2026-01-01", "2026-01-02", ["e5"]), **DEF)
    assert e.details["dataset"]["name"] == "t" and "new_dataset: true" in str(e)
    assert K.find(str(root), "t_other") is None
    r = ap(root, "t_other", records=rows("2026-01-01", ["e5"]),
           cover=cov("2026-01-01", "2026-01-02", ["e5"]), new_dataset=True, **DEF)
    assert r["created"]
    # Another window entirely is not similar.
    assert ap(root, "t_later", records=rows("2026-03-01", ["e1"]),
              cover=cov("2026-03-01", "2026-03-02", ["e1"]), **DEF)["created"]


# ── cover shape follows the dataset ───────────────────────────────────────

def test_cover_shape_on_a_dataset_without_a_time_column(root):
    recs = [{"host": "h1", "os": "linux"}, {"host": "h2", "os": "mac"}]
    r = ap(root, "hosts", records=recs, cover={"entities": ["h1", "h2"]}, key=["host"], entity_col="host")
    assert r["created"] and r["covers"] == [{"entities": ["h1", "h2"], "provisional": False}]
    refused("bad_cover", K.append, str(root), "hosts", records=recs,
            cover={"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["h1"]})
    e = refused("cover_would_remove", K.append, str(root), "hosts", records=recs[:1],
                cover={"entities": ["h1", "h2"]})
    assert e.details["remove_absent"] == [{"entities": ["h2"]}]      # no window: no time column
    r = ap(root, "hosts", records=recs[:1], cover={"entities": ["h1", "h2"]},
           remove_absent=e.details["remove_absent"])
    assert r["rows_removed"] == 1 and r["row_count"] == 1
    m = K.missing(str(root), "hosts", entities=["h1", "h3"])
    assert [g["entities"] for g in m["missing"]] == [["h3"]] and "windows" not in m["missing"][0]


def test_a_snapshot_cover_on_a_dataset_with_neither_column(root):
    ap(root, "prices", records=[{"sku": "a", "usd": 1.0}, {"sku": "b", "usd": 2.0}], cover={}, key=["sku"])
    # The batch is the whole table: a row it lacks goes, and no place has to be named.
    r = ap(root, "prices", records=[{"sku": "a", "usd": 1.5}], cover={})
    assert (r["rows_replaced"], r["rows_removed"], r["row_count"]) == (1, 1, 1)
    # An empty snapshot over stored rows is the guarded case; its place is {}.
    e = refused("cover_would_remove", K.append, str(root), "prices", records=[], cover={})
    assert e.details["remove_absent"] == [{}]
    r = ap(root, "prices", records=[], cover={}, remove_absent=[{}])
    assert r["rows_removed"] == 1 and r["row_count"] == 0


# ── definition, columns, rows ─────────────────────────────────────────────

def test_definition_rules(root):
    e = refused("bad_definition", K.append, str(root), "d", records=rows("2026-01-01", ["e1"]),
                key=["ts"], time_col="ts", entity_col="e")
    assert "['ts', 'e']" in str(e)                     # the key to send
    refused("bad_definition", K.append, str(root), "d", records=[{"x": 1.5, "v": 1}], key=["x"])
    refused("bad_time_value", K.append, str(root), "d", records=[{"t": 1767225600, "v": 1}],
            key=["t"], time_col="t")
    ap(root, "d", records=rows("2026-01-01", ["e1"]), **DEF)
    assert ap(root, "d", records=rows("2026-01-01", ["e1"]), **DEF)["created"] is False
    e = refused("definition_differs", K.append, str(root), "d", records=[], key=["e"])
    assert e.status == 409


def test_unknown_name_without_a_key_is_404_and_names_search(root):
    e = refused("unknown_dataset", K.append, str(root), "orders", records=[{"a": 1}])
    assert e.status == 404 and "dataset_search" in str(e) and "Send key only to create" in str(e)


@pytest.mark.parametrize("name", ["order", "group", "values", "Orders", "ds_0123456789abcdef", "com1",
                                  "9lives"])
def test_names_that_cannot_be_used_bare_are_refused(root, name):
    refused("bad_name", K.append, str(root), name, records=[{"a": 1}], key=["a"])
    assert K.names(str(root)) == []


def test_columns_differ_and_add_columns(root):
    ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-02", ["e1"]), **DEF)
    extra = [dict(r, w=1) for r in rows("2026-01-02", ["e1"])]
    e = refused("columns_differ", K.append, str(root), "t", records=extra,
                cover=cov("2026-01-02", "2026-01-03", ["e1"]))
    assert e.status == 409 and "add_columns: true" in str(e) and "it will be NULL in the rows" in str(e)
    assert len(stored(root)) == 3
    other_type = [dict(r, v="x") for r in rows("2026-01-02", ["e1"])]
    e = refused("columns_differ", K.append, str(root), "t", records=other_type,
                cover=cov("2026-01-02", "2026-01-03", ["e1"]))
    assert e.details["differences"][0]["column"] == "v"
    r = ap(root, records=extra, cover=cov("2026-01-02", "2026-01-03", ["e1"]), add_columns=True)
    assert r["rows_added"] == 3
    m = K.find(str(root), "t")
    cols, out = K.read_rows(m, limit=100)
    assert cols == ["ts", "e", "v", "w"]
    assert sorted((r["ts"][:10], r["w"]) for r in out) == [("2026-01-01", None)] * 3 + [("2026-01-02", 1)] * 3


def test_integer_widths_and_an_integer_beyond_2_53_into_double(root):
    ap(root, "m", records=[{"k": 1, "x": 0.5}], key=["k"])
    assert ap(root, "m", records=[{"k": 2, "x": 3}])["rows_added"] == 1      # an int into DOUBLE
    e = refused("columns_differ", K.append, str(root), "m", records=[{"k": 3, "x": 2 ** 53 + 1}])
    assert "2^53" in str(e)


def test_null_and_duplicate_keys(root):
    e = refused("null_key", K.append, str(root), "t", records=[{"ts": None, "e": "e1", "v": 1}], **DEF)
    assert e.details["examples"]
    b = rows("2026-01-01", ["e1"])
    e = refused("duplicate_key", K.append, str(root), "t", records=b + [dict(b[0]), dict(b[1], v=7)], **DEF)
    assert "1 are identical repeats and 1 differ" in str(e)
    assert "do not keep one of them at random" in str(e)
    assert K.find(str(root), "t") is None


def test_csv_offsets_and_leading_zero_ids(root):
    (root / "b.csv").write_text("ts,e,v\n2026-01-01T05:00:00+02:00,007,1\n2026-01-01T06:00:00Z,012,2\n")
    r = ap(root, path=str(root / "b.csv"), cover=cov("2026-01-01", "2026-01-02", ["007", "012"]), **DEF)
    assert r["rows_added"] == 2
    assert stored(root) == [("007", "2026-01-01T03:00:00Z", 1), ("012", "2026-01-01T06:00:00Z", 2)]
    assert K.missing(str(root), "t", "2026-01-01", "2026-01-02", ["007"])["missing"] == []
    (root / "c.csv").write_text("ts,e,v\n2026-01-01T03:00:00Z,007,1\n")
    assert ap(root, path=str(root / "c.csv"))["rows_unchanged"] == 1          # '007' matched by key


def test_csv_ids_that_look_like_numbers_stay_as_written(root):
    # Read as numbers, 1e5 would become 100000.0 and 12.50 would become 12.5.
    (root / "b.csv").write_text("ts,e,v\n2026-01-01T00:00:00Z,1e5,1\n2026-01-01T00:00:00Z,12.50,2\n")
    ap(root, path=str(root / "b.csv"), cover=cov("2026-01-01", "2026-01-02", ["1e5", "12.50"]), **DEF)
    assert [e for e, _t, _v in stored(root)] == ["12.50", "1e5"]
    assert K.missing(str(root), "t", "2026-01-01", "2026-01-02", ["1e5", "12.50"])["missing"] == []


def test_jsonl_offsets_are_applied(root):
    (root / "b.jsonl").write_text('{"ts": "2026-01-01T05:00:00+02:00", "e": 7, "v": 1}\n'
                                  '{"ts": "2026-01-01T06:00:00+02:00", "e": 12, "v": 1}\n')
    ap(root, path=str(root / "b.jsonl"), **DEF)
    assert stored(root) == [("12", "2026-01-01T04:00:00Z", 1), ("7", "2026-01-01T03:00:00Z", 1)]


def test_a_relative_path_is_refused(root):
    (root / "b.csv").write_text("ts,e,v\n")
    e = refused("path_not_absolute", K.append, str(root), "t", path="b.csv", **DEF)
    assert "os.path.abspath" in str(e)


def test_a_file_outside_the_project_is_refused_with_the_no_copy_advice(root, tmp_path):
    outside = tmp_path / "secret.csv"
    outside.write_text("ts,e,v\n2026-01-01T00:00:00Z,e1,1\n")
    (root / "link.csv").symlink_to(outside)
    e = refused("path_refused", K.append, str(root), "t", path=str(root / "link.csv"), **DEF)
    assert e.status == 403 and "Do not copy the file somewhere else" in str(e)
    assert K.find(str(root), "t") is None


def test_an_entity_set_in_a_cover_is_resolved_and_named(root):
    from app.utils import entity_sets as es
    es.save(str(root), "fleet", ["e1", "e2"])
    r = ap(root, records=rows("2026-01-01", ["e1", "e2"]),
           cover=cov("2026-01-01", "2026-01-02", "@fleet"), **DEF)
    assert r["entity_sets"] == ["@fleet@v1"] and r["covers"][0]["entities"] == ["e1", "e2"]


def test_many_entities_take_a_list_of_covers(root, monkeypatch):
    from app.utils import dataset_covers as dc
    monkeypatch.setattr(dc, "MAX_ENTITIES_PER_COVER", 2)
    e = refused("too_many_entities", K.append, str(root), "t", records=rows("2026-01-01", ["a", "b", "c"]),
                cover=cov("2026-01-01", "2026-01-02", ["a", "b", "c"]), **DEF)
    assert "list of covers" in str(e)
    r = ap(root, records=rows("2026-01-01", ["a", "b", "c"]),
           cover=[cov("2026-01-01", "2026-01-02", ["a", "b"]), cov("2026-01-01", "2026-01-02", ["c"])], **DEF)
    assert r["rows_added"] == 9 and len(r["covers"]) == 2


# ── commit and concurrency ────────────────────────────────────────────────

def test_a_commit_that_fails_before_the_rename_changes_nothing(root, monkeypatch):
    ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-02", ["e1"]), **DEF)
    real = ds._write_meta

    def boom(*a, **k):
        raise OSError("disk gone")
    monkeypatch.setattr(ds, "_write_meta", boom)
    with pytest.raises(OSError):
        K.append(str(root), "t", records=rows("2026-01-02", ["e1"]), cover=cov("2026-01-02", "2026-01-03", ["e1"]))
    monkeypatch.setattr(ds, "_write_meta", real)
    m = K.find(str(root), "t")
    assert m["commit"] == 1 and len(stored(root)) == 3
    ddir = ds.store_root() / m["id"]
    assert len(list((ddir / "parts").glob("*.parquet"))) == 2      # the crashed write's file is left
    ap(root, records=rows("2026-01-03", ["e1"]), cover=cov("2026-01-03", "2026-01-04", ["e1"]))
    named = {p["file"] for p in K.find(str(root), "t")["parts"].values()}
    on_disk = {f"parts/{p.name}" for p in (ddir / "parts").glob("*.parquet")}
    assert on_disk == named                                     # ... and swept by the next write


def test_two_writers_at_once_lose_no_row(root):
    ap(root, records=rows("2026-01-01", ["e0"]), **DEF)
    errs = []

    def write(i):
        try:
            K.append(str(root), "t", records=rows("2026-01-02", [f"e{i}"]),
                     cover=cov("2026-01-02", "2026-01-03", [f"e{i}"]))
        except Exception as e:  # noqa: BLE001
            errs.append(e)
    ts = [threading.Thread(target=write, args=(i,)) for i in range(1, 7)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert errs == []
    assert len(stored(root)) == 3 * 7
    assert K.find(str(root), "t")["commit"] == 7


def test_two_first_batches_with_different_types_one_is_refused(root):
    results = []

    def write(v):
        try:
            results.append(K.append(str(root), "t", records=[{"ts": "2026-01-01T00:00:00Z", "e": "e1", "v": v}],
                                    **DEF)["created"])
        except K.KeyedError as e:
            results.append(e.code)
    # BIGINT and BOOLEAN conflict in either order (a text column would take
    # a later number as text, by design: "007" must stay "007").
    ts = [threading.Thread(target=write, args=(v,)) for v in (1, True)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(map(str, results)) == ["True", "columns_differ"]


def test_drop_moves_to_the_trash_and_frees_the_name(root):
    did = ap(root, records=rows("2026-01-01", ["e1"]), **DEF)["id"]
    assert ds.drop_dataset(did) is True
    assert K.find(str(root), "t") is None and not (ds.store_root() / did).exists()
    assert any(p.name.startswith(did) for p in (ds.store_root() / ".trash").iterdir())
    assert ap(root, records=rows("2026-01-01", ["e1"]), **DEF)["id"] != did


# ── reading: analyze, describe, preview ───────────────────────────────────

def _analyze(root, sql, **kw):
    from pathlib import Path
    from app.utils.analytics.analyze import run_analyze
    return run_analyze(sql=sql, resolve_path=lambda p: Path(root) / p, project_root=str(root), **kw)


def test_analyze_reads_a_keyed_dataset_by_its_name(root):
    ap(root, "orders", records=rows("2026-01-01", ["e1", "e2"]) + rows("2026-01-02", ["e1"]), **DEF)
    out = _analyze(root, "SELECT e, count(*) AS n FROM orders GROUP BY e ORDER BY e")
    assert out.get("rows") == [{"e": "e1", "n": 6}, {"e": "e2", "n": 3}], out
    (src,) = out["lineage"]["inputs"]
    assert src["storage"] == "keyed" and src["name"] == "orders" and src["commit"] == 1


def test_analyze_finds_a_keyed_name_in_a_macro_table_position(root):
    ap(root, "bins", records=[{"e": "a", "ts": "2026-01-01T00:00:05Z", "v": 1}], **DEF)
    ap(root, "legs", records=[{"leg": "L1", "e": "a", "s": 0, "x": 10}], key=["leg"])
    # ``legs`` appears only as a macro's table argument, where the SQL parser
    # sees a column, not a table.
    out = _analyze(root, "WITH p AS (SELECT e, 5 AS w FROM bins) SELECT iv.leg AS leg "
                         "FROM interval_join(p, legs, 'e', 'w', 's', 'x')")
    assert out.get("rows") == [{"leg": "L1"}], out


def test_describe_and_preview_of_a_keyed_dataset(root):
    did = ap(root, records=rows("2026-01-01", ["e1"]), cover=cov("2026-01-01", "2026-01-02", ["e1"]),
             label="t.minute", **DEF)["id"]
    d = ds.public_describe(ds.load_meta(did))
    assert d["key"] == ["e", "ts"] and d["read_with"] == "t" and d["label"] == "t.minute"
    assert d["covers"][0]["entities"] == ["e1"] and d["partitions"][0]["row_count"] == 3
    page = ds.read_rows(did, limit=2, offset=1)
    assert page["row_count"] == 3 and page["returned"] == 2 and page["truncated"] is False


def test_the_catalogue_lists_a_keyed_dataset(root):
    from app.utils.entity_sets import project_key
    ap(root, records=rows("2026-01-01", ["e1"]), label="t.minute", **DEF)
    page = dataset_catalog.query(project_key=project_key(str(root)), kind="keyed")
    assert [d["name"] for d in page["datasets"]] == ["t"]
