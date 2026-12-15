"""interval_join / asof_join macros (design/data-reuse-spec.md §4, H4).

Covers the H4, D-49, D-63 and pass-7 H4 rows of spec §10.1.  Queries run
through primitives.run (the guarded, locked engine); one case per macro
also runs through the analyze tool's real execution path (the seam).
"""
import random
import re

import pytest

pytest.importorskip("duckdb")
pytest.importorskip("sqlglot")

from app.utils.analytics import primitives  # noqa: E402
from app.utils.analytics.engine import AnalyticsError  # noqa: E402
from app.utils.analytics.primitives import DESCRIPTIONS, MACROS, TABLE_ARGS, run  # noqa: E402


@pytest.fixture
def csv(tmp_path):
    def make(name, text):
        p = tmp_path / f"{name}.csv"
        p.write_text(text.strip() + "\n")
        return p
    return make


def rows(sql, **inputs):
    return run(sql, inputs).rows


def err(sql, **inputs) -> AnalyticsError:
    with pytest.raises(AnalyticsError) as e:
        run(sql, inputs)
    return e.value


IJ = ("SELECT tiid, w, iv.name, n_matches, ambiguous FROM "
      "interval_join(p, l, 'tiid', 'w', 's', 'e'{}) ORDER BY tiid NULLS LAST, w")


@pytest.fixture
def pl(csv):
    p = csv("p", "tiid,w\na,5\na,10\na,20\nb,5\n,5")
    l = csv("l", "tiid,s,e,rk,name\na,0,10,2,L1\na,5,10,1,L2\na,10,20,1,L3\na,10,20,1,L4")
    return {"p": p, "l": l}


# -- matching ----------------------------------------------------------------

def test_half_open_default_and_unmatched_points_kept(pl):
    got = rows(IJ.format(""), **pl)
    assert [(r[0], r[1]) for r in got] == [("a", 5), ("a", 10), ("a", 20), ("b", 5), (None, 5)]
    by = {(r[0], r[1]): r[2:] for r in got}
    assert by[("a", 5)] == ("L2", 2, False)         # latest start wins, 2 candidates
    assert by[("a", 10)][1:] == (2, True)           # 10 is not in [0,10) or [5,10)
    assert by[("a", 10)][0] in {"L3", "L4"}
    assert by[("a", 20)] == (None, 0, False)        # end is exclusive
    assert by[("b", 5)] == (None, 0, False)         # no interval of that entity
    assert by[(None, 5)] == (None, 0, False)        # NULL entity kept unmatched


def test_closed_both_includes_the_end(pl):
    by = {(r[0], r[1]): r[2:] for r in rows(IJ.format(", closed := 'both'"), **pl)}
    assert by[("a", 10)][1] == 4
    assert by[("a", 20)][1:] == (2, True) and by[("a", 20)][0] in {"L3", "L4"}


def test_closed_other_value_errors(pl):
    e = err(IJ.format(", closed := 'right'"), **pl)
    assert "closed must be left|both" in str(e)
    assert rows(IJ.format(", closed := 'left'"), **pl)   # positive control


def test_invalid_intervals_are_ignored(csv):
    p = csv("p", "tiid,w\na,5")
    l = csv("l", "tiid,s,e,name\na,8,2,REV\na,5,5,EMPTY\n,0,10,NOENT\na,,10,NOSTART\na,4,6,OK")
    assert rows(IJ.format(""), p=p, l=l) == [("a", 5, "OK", 1, False)]


# -- tie rules ---------------------------------------------------------------

def _pick(csv, legs, extra=""):
    p = csv("p", "tiid,w\na,5")
    l = csv("l", "tiid,s,e,rk,tb,name\n" + legs)
    (r,) = rows(IJ.format(extra), p=p, l=l)
    return r[2:]


def test_largest_priority_beats_latest_start(csv):
    # Without priority the latest start (LATE) wins; with it the largest value
    # does (design/dataset-store-request-v3.md C5).
    legs = "a,0,10,2,1,EARLY\na,5,10,1,1,LATE"
    assert _pick(csv, legs) == ("LATE", 2, False)
    assert _pick(csv, legs, ", priority := 'rk'") == ("EARLY", 2, False)


def test_request_v3_t11_point_in_two_intervals(csv):
    # T11: one row for the point, n_matches = 2, the interval with the larger p.
    pts = csv("pts", "tiid,w\na,5")
    ivs = csv("ivs", "tiid,s,e,p,name\na,4,20,1,LOW\na,0,10,9,HIGH")
    sql = ("SELECT iv.name, iv.p, n_matches, ambiguous FROM "
           "interval_join(pts, ivs, 'tiid', 'w', 's', 'e'{})")
    assert rows(sql.format(", priority := 'p'"), pts=pts, ivs=ivs) == [("HIGH", 9, 2, False)]
    # Control: the fixture returns LOW (latest start) unless priority is applied.
    assert rows(sql.format(""), pts=pts, ivs=ivs) == [("LOW", 1, 2, False)]


def test_null_priority_sorts_last(csv):
    # NULLRK has the later start, so it wins unless priority is applied.
    legs = "a,5,10,,1,NULLRK\na,0,10,9,1,RK9"
    assert _pick(csv, legs)[0] == "NULLRK"
    assert _pick(csv, legs, ", priority := 'rk'") == ("RK9", 2, False)
    # NULL is last, not smallest: it loses to a negative value as well.
    assert _pick(csv, "a,5,10,,1,NULLRK\na,0,10,-3,1,NEG", ", priority := 'rk'") == (
        "NEG", 2, False)


def test_a_column_named_priority_does_not_collide_with_the_parameter(csv):
    # Spec pass 7 named the parameter priority_col for fear of this collision.
    pts = csv("pts", "tiid,w,priority\na,5,3")
    ivs = csv("ivs", "tiid,s,e,priority,name\na,4,20,1,LOW\na,0,10,9,HIGH")
    sql = ("SELECT priority, iv.priority AS iv_priority, iv.name, n_matches FROM "
           "interval_join(pts, ivs, 'tiid', 'w', 's', 'e'{})")
    assert rows(sql.format(", priority := 'priority'"), pts=pts, ivs=ivs) == [(3, 9, "HIGH", 2)]
    assert rows(sql.format(""), pts=pts, ivs=ivs) == [(3, 1, "LOW", 2)]


def test_the_old_parameter_name_is_refused_with_the_signature(pl):
    e = err(IJ.format(", priority_col := 'rk'"), **pl)
    assert e.kind == "binder" and "priority := NULL" in str(e)
    assert rows(IJ.format(", priority := 'rk'"), **pl)       # positive control


def test_earliest_end_breaks_equal_start(csv):
    assert _pick(csv, "a,0,20,1,1,LONG\na,0,10,1,1,SHORT") == ("SHORT", 2, False)


def test_tiebreak_col_resolves_a_full_tie(csv):
    legs = "a,0,10,1,2,B\na,0,10,1,1,A"
    name, n, amb = _pick(csv, legs)
    assert (n, amb) == (2, True) and name in {"A", "B"}
    assert _pick(csv, legs, ", tiebreak_col := 'tb'") == ("A", 2, False)


def test_tie_on_tiebreak_value_is_still_ambiguous(csv):
    name, n, amb = _pick(csv, "a,0,10,1,1,A\na,0,10,1,1,B", ", tiebreak_col := 'tb'")
    assert (n, amb) == (2, True)


def test_iv_carries_every_interval_column(pl):
    (iv,) = rows("SELECT iv FROM interval_join(p, l, 'tiid', 'w', 's', 'e') "
                 "WHERE tiid = 'a' AND w = 5", **pl)[0]
    assert iv == {"tiid": "a", "s": 5, "e": 10, "rk": 1, "name": "L2"}


# -- type and unit guards (D-12, D-32) ---------------------------------------

def test_type_family_mismatch_errors_and_integer_widths_pass(pl):
    e = err("WITH d AS (SELECT tiid, w::DOUBLE AS w FROM p) "
            "SELECT * FROM interval_join(d, l, 'tiid', 'w', 's', 'e')", **pl)
    assert "ts_col and start_col type families differ; cast explicitly" in str(e)
    got = rows("WITH q AS (SELECT tiid, w::BIGINT AS w FROM p), "
               "k AS (SELECT tiid, s::INTEGER AS s, e::INTEGER AS e, name FROM l) "
               "SELECT count(*), sum(n_matches) FROM interval_join(q, k, 'tiid', 'w', 's', 'e')",
               **pl)
    assert got == [(5, 4)]


def test_ms_vs_s_errors_and_converted_points_pass(csv):
    p = csv("p", "tiid,w\na,1700000005000\na,1700000015000")
    l = csv("l", "tiid,s,e,name\na,1700000000,1700000010,L1")
    e = err("SELECT * FROM interval_join(p, l, 'tiid', 'w', 's', 'e')", p=p, l=l)
    assert "ts and interval bounds differ by >100x; ms vs s?" in str(e)
    got = rows("WITH q AS (SELECT tiid, w // 1000 AS w FROM p) "
               "SELECT w, iv.name, n_matches FROM interval_join(q, l, 'tiid', 'w', 's', 'e') ORDER BY w",
               p=p, l=l)
    assert got == [(1700000005, "L1", 1), (1700000015, None, 0)]


def test_unit_guard_does_not_apply_to_timestamps(csv):
    p = csv("p", "tiid,w\na,2026-01-01 00:00:05")
    l = csv("l", "tiid,s,e,name\na,2026-01-01 00:00:00,2026-01-01 00:00:10,L1")
    assert rows("SELECT iv.name FROM interval_join(p, l, 'tiid', 'w', 's', 'e')", p=p, l=l) == [
        ("L1",)]


def test_point_cte_is_materialized():
    # D-36: the row_number join-back id must be computed once.
    assert "__z_ij_p AS MATERIALIZED" in primitives._INTERVAL_JOIN
    assert "__z_aj_p AS MATERIALIZED" in primitives._ASOF_JOIN


def test_threads_do_not_change_unambiguous_results(tmp_path):
    # D-11: only rows flagged ambiguous may differ between plans.
    rnd = random.Random(7)
    pts = ["pid,tiid,w"] + [f"{i},e{i % 40},{rnd.randrange(0, 1000)}" for i in range(6000)]
    legs = ["tiid,s,e,rk,name"]
    for k in range(4000):
        s = rnd.randrange(0, 950)
        legs.append(f"e{k % 40},{s},{s + rnd.choice([10, 50])},{rnd.choice([1, 2])},n{k}")
    (tmp_path / "p.csv").write_text("\n".join(pts) + "\n")
    (tmp_path / "l.csv").write_text("\n".join(legs) + "\n")
    sql = ("SELECT pid, iv.name, n_matches, ambiguous FROM "
           "interval_join(p, l, 'tiid', 'w', 's', 'e', priority := 'rk') ORDER BY pid")
    ins = {"p": tmp_path / "p.csv", "l": tmp_path / "l.csv"}
    one = run(sql, ins, threads=1).rows
    eight = run(sql, ins, threads=8).rows
    assert len(one) == len(eight) == 6000
    assert any(r[3] for r in one), "fixture has no ties; the test proves nothing"
    assert any(r[2] > 1 and not r[3] for r in one)
    for a, b in zip(one, eight):
        assert (a[0], a[2], a[3]) == (b[0], b[2], b[3])
        if not a[3]:
            assert a[1] == b[1]


# -- output-name guard (D-49) and nested names (D-63) ------------------------

@pytest.mark.parametrize("col", ["n_matches", "ambiguous", "iv"])
def test_points_with_an_output_column_error_even_when_empty(pl, col):
    msg = "points already have column iv/n_matches/ambiguous; rename them before chaining"
    e = err(f"WITH q AS (SELECT *, 1 AS {col} FROM p) "
            "SELECT * FROM interval_join(q, l, 'tiid', 'w', 's', 'e')", **pl)
    assert msg in str(e)
    e = err(f"WITH q AS (SELECT *, 1 AS {col} FROM p WHERE false) "
            "SELECT * FROM interval_join(q, l, 'tiid', 'w', 's', 'e')", **pl)
    assert msg in str(e)
    # A similar but different name does not trip the guard.
    assert rows(f"WITH q AS (SELECT *, 1 AS {col}_x FROM p) "
                "SELECT count(*) FROM interval_join(q, l, 'tiid', 'w', 's', 'e')", **pl) == [(5,)]


@pytest.fixture
def chain(csv):
    return {
        "bins": csv("bins", "tiid,w\na,5\na,12\nb,3"),
        "contact_legs": csv("contact_legs", "tiid,s,e,leg_rank\na,0,10,1\na,0,10,1\na,10,20,1"),
        "sw_versions": csv("sw_versions", "tiid,since,ver\na,0,v1\na,10,v2\na,10,v2b"),
    }


def test_documented_chaining_keeps_both_flags(chain):
    sql = primitives.CHAINING_EXAMPLE + " ORDER BY tiid, w"
    res = run(sql, chain)
    for c in ("leg", "leg_n", "leg_ambiguous", "sw", "sw_ambiguous"):
        assert c in res.columns, c
    assert not {"ambiguous", "iv", "st", "n_ties", "n_matches"} & set(res.columns)
    by = {(r[0], r[1]): dict(zip(res.columns, r)) for r in res.rows}
    assert by[("a", 5)]["leg_ambiguous"] is True and by[("a", 5)]["sw_ambiguous"] is False
    assert by[("a", 12)]["leg_ambiguous"] is False and by[("a", 12)]["sw_ambiguous"] is True
    assert by[("b", 3)]["leg"] is None and by[("b", 3)]["sw"] is None


def test_unrenamed_chain_errors(chain):
    e = err("WITH legs AS (SELECT * FROM interval_join(bins, contact_legs, 'tiid', 'w', 's', 'e')) "
            "SELECT * FROM asof_join(legs, sw_versions, 'tiid', 'w', 'since')", **chain)
    assert "asof_join: points already have column st/n_ties/ambiguous" in str(e)


def test_nested_struct_field_named_like_output_does_not_fire(csv):
    # D-63: the intervals are themselves an interval_join output, so the
    # first join's iv struct has fields n_matches/ambiguous.  Feeding that
    # result (top level renamed) into a second join must succeed.
    p = csv("p", "tiid,w\na,5\na,15")
    legs = csv("legs", "tiid,s,e\na,0,10\na,10,20")
    win = csv("win", "tiid,ws,we\na,0,100")
    pre = ("WITH ivs AS (SELECT * FROM interval_join(legs, win, 'tiid', 's', 'ws', 'we')), "
           "p2 AS (SELECT * EXCLUDE (iv, n_matches, ambiguous), iv AS leg, n_matches AS leg_n, "
           "ambiguous AS leg_amb FROM interval_join(p, ivs, 'tiid', 'w', 's', 'e')) ")
    types = run(pre + "SELECT typeof(leg) FROM p2 LIMIT 1", {"p": p, "legs": legs, "win": win}).rows
    assert "ambiguous BOOLEAN" in types[0][0] and "n_matches BIGINT" in types[0][0]
    got = rows(pre + "SELECT w, leg.s AS leg_s, iv.s AS iv_s, n_matches FROM "
                     "interval_join(p2, legs, 'tiid', 'w', 's', 'e') ORDER BY w",
               p=p, legs=legs, win=win)
    assert got == [(5, 0, 0, 1), (15, 10, 10, 1)]
    # The same chain with a top-level ambiguous still errors, empty or not.
    for where in ("", " WHERE false"):
        e = err("WITH ivs AS (SELECT * FROM interval_join(legs, win, 'tiid', 's', 'ws', 'we')), "
                f"p2 AS (SELECT * FROM interval_join(p, ivs, 'tiid', 'w', 's', 'e'){where}) "
                "SELECT * FROM interval_join(p2, legs, 'tiid', 'w', 's', 'e')",
                p=p, legs=legs, win=win)
        assert "points already have column iv/n_matches/ambiguous" in str(e)


def test_engine_refuses_duplicate_output_columns(pl):
    e = err("SELECT true AS ambiguous, false AS ambiguous FROM p", **pl)
    assert e.kind == "duplicate_output_column"
    assert "ambiguous" in str(e) and "interval_join chaining" in str(e)
    e = err("SELECT 1 AS Ambiguous, 2 AS ambiguous FROM p", **pl)
    assert e.kind == "duplicate_output_column"
    assert rows("SELECT true AS ambiguous, false AS leg_ambiguous FROM p LIMIT 1", **pl) == [
        (True, False)]


# -- asof_join (D-23) ----------------------------------------------------------

AJ = ("SELECT tiid, w, st.ver, n_ties, ambiguous FROM asof_join(p, s, 'tiid', 'w', 'since'{}) "
      "ORDER BY tiid NULLS LAST, w NULLS LAST")


@pytest.fixture
def ps(csv):
    p = csv("p", "tiid,w\na,-1\na,5\na,10\na,20\nb,5\n,5\na,")
    s = csv("s", "tiid,since,ver,tb\na,0,v0,1\na,10,v1,1\na,10,v1b,2\na,,vnull,0\n,0,vnoent,0")
    return {"p": p, "s": s}


def test_asof_at_or_before_and_null_rules(ps):
    got = rows(AJ.format(""), **ps)
    by = {(r[0], r[1]): r[2:] for r in got}
    assert len(got) == 7                                  # every point kept
    assert by[("a", -1)] == (None, 0, False)              # no prior state
    assert by[("a", 5)] == ("v0", 1, False)
    assert by[("a", 10)][1:] == (2, True)                 # stamped exactly at ts applies; tie
    assert by[("a", 20)][1:] == (2, True)
    assert by[("b", 5)] == (None, 0, False)               # NULL-entity state never matches
    assert by[(None, 5)] == (None, 0, False)
    assert by[("a", None)] == (None, 0, False)
    assert "vnull" not in {r[2] for r in got}             # NULL state_ts ignored


def test_asof_tiebreak(ps):
    by = {(r[0], r[1]): r[2:] for r in rows(AJ.format(", tiebreak_col := 'tb'"), **ps)}
    assert by[("a", 10)] == ("v1", 2, False)
    assert by[("a", 5)] == ("v0", 1, False)


def test_asof_guards(ps):
    e = err("WITH d AS (SELECT tiid, w::DOUBLE AS w FROM p) "
            "SELECT * FROM asof_join(d, s, 'tiid', 'w', 'since')", **ps)
    assert "asof_join: ts_col and state_ts_col type families differ" in str(e)
    for where in ("", " WHERE false"):
        e = err(f"WITH q AS (SELECT *, 0 AS n_ties FROM p{where}) "
                "SELECT * FROM asof_join(q, s, 'tiid', 'w', 'since')", **ps)
        assert "points already have column st/n_ties/ambiguous" in str(e)
    assert rows("WITH q AS (SELECT *, 0 AS n_matches FROM p) "
                "SELECT count(*) FROM asof_join(q, s, 'tiid', 'w', 'since')", **ps) == [(7,)]


# -- registration, conventions, prompt -----------------------------------------

def test_registered_described_and_table_args():
    assert TABLE_ARGS["interval_join"] == (0, 1)
    assert TABLE_ARGS["asof_join"] == (0, 1)
    assert DESCRIPTIONS["interval_join"].startswith("interval_join(")
    assert DESCRIPTIONS["asof_join"].startswith("asof_join(")
    d = DESCRIPTIONS["interval_join"]
    assert "priority := 'col'" in d and "largest priority" in d and "priority_col" not in d
    assert "__z_tfam" not in DESCRIPTIONS and "__z_top" not in DESCRIPTIONS
    idx = {name: i for i, m in enumerate(MACROS)
           for name in [re.search(r"CREATE MACRO (\w+)", m).group(1)]}
    assert idx["__z_tfam"] < idx["interval_join"] and idx["__z_top"] < idx["interval_join"]
    assert idx["__z_tfam"] < idx["asof_join"] and idx["__z_top"] < idx["asof_join"]


def test_no_arrow_form_columns_in_macros():
    calls = [c for m in MACROS for c in re.findall(r"COLUMNS\(([^)]{0,40})", m)]
    assert calls and all(c.startswith("lambda c:") for c in calls), calls
    assert not any(re.search(r"COLUMNS\(\s*\w+\s*->", m) for m in MACROS)


def test_second_table_argument_is_guarded(pl):
    e = err("SELECT * FROM interval_join(p, '/etc/passwd', 'tiid', 'w', 's', 'e')", **pl)
    assert e.kind == "rejected" and "Argument 2" in str(e)


def test_prompt_lists_both_macros(monkeypatch):
    monkeypatch.setattr("app.mcp.builtin_tools.is_builtin_category_enabled",
                        lambda name: name == "datasets")
    from app.utils.session_context_prompt import _format_data_section
    text = "\n".join(_format_data_section())
    assert "interval_join" in text and "asof_join" in text
    assert "entity_distribution" in text


# -- seam: the analyze tool --------------------------------------------------------

def test_tool_registered_and_description_names_both():
    from app.mcp.builtin_tools import get_builtin_tools_for_category
    from app.mcp.tools.dataset_tools import AnalyzeTool
    assert AnalyzeTool in get_builtin_tools_for_category("datasets")
    desc = AnalyzeTool().description
    assert "interval_join(" in desc and "asof_join(" in desc
    assert "EXCLUDE (iv, n_matches, ambiguous)" in desc
    # What the model reads names the parameter it must write.
    assert "priority := " in desc and "priority_col" not in desc


def test_description_says_native_asof_join_works_and_its_example_runs(csv):
    # Request v3 C5, minimum: the model is told ASOF LEFT JOIN is available,
    # with one example.  The example is run as written, so it cannot rot.
    from app.mcp.tools.dataset_tools import AnalyzeTool
    from app.utils.analytics.analyze import ASOF_EXAMPLE
    desc = AnalyzeTool().description
    assert "ASOF LEFT JOIN" in desc and ASOF_EXAMPLE in desc
    points = csv("points", "entity,ts,value\na,5,1.0\na,15,2.0\nb,5,3.0")
    states = csv("states", "entity,since,ver\na,0,v1\na,12,v2")
    got = rows(ASOF_EXAMPLE + " ORDER BY p.entity, p.ts", points=points, states=states)
    assert got == [("a", 5, 1.0, "v1"), ("a", 15, 2.0, "v2"), ("b", 5, 3.0, None)]


@pytest.fixture
def proj(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    (root / "bins.csv").write_text("tiid,w\na,5\na,15\nb,5\n")
    (root / "legs.csv").write_text("tiid,s,e,name\na,0,10,L1\na,10,20,L2\n")
    (root / "sw.csv").write_text("tiid,since,ver\na,0,v1\na,12,v2\n")
    return root


@pytest.mark.asyncio
async def test_seam_interval_and_asof_join_through_the_tool(proj):
    from app.utils import dataset_store as ds
    from tests.test_analyze_tool_seam import _model_text
    text = await _model_text(proj, {
        "sql": "SELECT tiid, w, iv.name AS leg, n_matches FROM "
               "interval_join(b, l, 'tiid', 'w', 's', 'e') ORDER BY tiid, w",
        "inputs": {"b": "bins.csv", "l": "legs.csv"},
    })
    stored = [m for m in ds.list_datasets(conversation_id="conv-analyze")
              if (m.get("source") or {}).get("kind") == "analyze"]
    assert len(stored) == 1, text
    assert stored[0]["id"] in text
    assert ds.read_rows(stored[0]["id"])["rows"] == [
        {"tiid": "a", "w": 5, "leg": "L1", "n_matches": 1},
        {"tiid": "a", "w": 15, "leg": "L2", "n_matches": 1},
        {"tiid": "b", "w": 5, "leg": None, "n_matches": 0},
    ]
    text = await _model_text(proj, {
        "sql": "SELECT w, st.ver AS ver FROM asof_join(b, s, 'tiid', 'w', 'since') "
               "WHERE tiid = 'a' ORDER BY w",
        "inputs": {"b": "bins.csv", "s": "sw.csv"},
    })
    stored = [m for m in ds.list_datasets(conversation_id="conv-analyze")
              if (m.get("source") or {}).get("kind") == "analyze"]
    assert len(stored) == 2, text
    newest = [m for m in stored if m["id"] in text]
    assert len(newest) == 1
    assert ds.read_rows(newest[0]["id"])["rows"] == [{"w": 5, "ver": "v1"}, {"w": 15, "ver": "v2"}]


@pytest.mark.asyncio
async def test_seam_priority_picks_the_larger_value_through_the_tool(proj):
    # Request v3 T11 at the tool surface: (a, 5) lies in [4, 20) and [0, 10).
    from app.utils import dataset_store as ds
    from tests.test_analyze_tool_seam import _model_text
    (proj / "ranked.csv").write_text("tiid,s,e,p,name\na,4,20,1,LOW\na,0,10,9,HIGH\n")
    sql = ("SELECT w, iv.name AS leg, n_matches FROM "
           "interval_join(b, r, 'tiid', 'w', 's', 'e'{}) WHERE tiid = 'a' AND w = 5")
    text = await _model_text(proj, {"sql": sql.format(", priority := 'p'"),
                                    "inputs": {"b": "bins.csv", "r": "ranked.csv"}})
    stored = [m for m in ds.list_datasets(conversation_id="conv-analyze")
              if (m.get("source") or {}).get("kind") == "analyze"]
    assert len(stored) == 1, text
    assert ds.read_rows(stored[0]["id"])["rows"] == [{"w": 5, "leg": "HIGH", "n_matches": 2}]
    # Control: without priority the same call returns the other interval.
    text = await _model_text(proj, {"sql": sql.format(""),
                                    "inputs": {"b": "bins.csv", "r": "ranked.csv"}})
    newest = [m for m in ds.list_datasets(conversation_id="conv-analyze")
              if (m.get("source") or {}).get("kind") == "analyze" and m["id"] in text]
    assert len(newest) == 1, text
    assert ds.read_rows(newest[0]["id"])["rows"] == [{"w": 5, "leg": "LOW", "n_matches": 2}]


@pytest.mark.asyncio
async def test_seam_duplicate_columns_refused_and_nothing_stored(proj):
    from app.utils import dataset_store as ds
    from tests.test_analyze_tool_seam import _model_text
    text = await _model_text(proj, {
        "sql": "SELECT true AS ambiguous, false AS ambiguous FROM b",
        "inputs": {"b": "bins.csv"},
    })
    assert "duplicate column names" in text and "ambiguous" in text
    stored = [m for m in ds.list_datasets(conversation_id="conv-analyze")
              if (m.get("source") or {}).get("kind") == "analyze"]
    assert stored == []
    # Positive control: renamed, it is stored.
    text = await _model_text(proj, {
        "sql": "SELECT true AS ambiguous, false AS leg_ambiguous FROM b",
        "inputs": {"b": "bins.csv"},
    })
    stored = [m for m in ds.list_datasets(conversation_id="conv-analyze")
              if (m.get("source") or {}).get("kind") == "analyze"]
    assert len(stored) == 1 and stored[0]["id"] in text
