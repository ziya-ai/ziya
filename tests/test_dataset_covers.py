"""Declared coverage (app/utils/dataset_covers.py; design/dataset-reuse.md, "Covers").

The request's tests T5, T6 and T7 (design/dataset-store-request-v3.md §8) are
asserted here at the level of the rules; the same tests through the tools and
the HTTP routes live with those.  The random test compares the stored state
against a model that is too slow to ship and too simple to be wrong: for
every (entity, hour) cell, the state of the last cover that touched it.

Pass 9 (review round 2) changed: replies group windows under each entity
list; a cover's shape follows the dataset's columns; `provisional` is
tri-state; one write may carry several covers; `holes` is gone.
"""
import datetime as dt
import json
import random
import re

import pytest

from app.utils import dataset_covers as C

NOW = C.parse_time("2026-12-12T00:00:00Z")
D1, D2, D3, D4 = (C.parse_time(f"2026-01-0{d}") for d in (1, 2, 3, 4))
H = 3_600_000_000


def cover(t0, t1, entities, provisional=None, **kw):
    raw = {"t0": t0, "t1": t1, "entities": entities}
    if provisional is not None:
        raw["provisional"] = provisional
    return C.normalize_cover(raw, now_us=NOW, **kw)


def cov(*covers):
    return C.replay(covers)


def ask(c, t0, t1, entities, **kw):
    a, b = C.parse_window(t0, t1)
    ents = C.normalize_entities(entities)
    return C.answer(c, a, b, ents, **kw)


def items(groups):
    """Order-free form of a reply list: one (t0, t1, entities) per window."""
    out = []
    for g in groups:
        ents = g["entities"] if g["entities"] == "all" else tuple(g["entities"])
        out.extend((w[0], w[1], ents) for w in g["windows"])
    return sorted(out, key=lambda x: (x[0], x[1], str(x[2])))


# ── time ──────────────────────────────────────────────────────────────────

def test_times_parse_to_the_same_instant_whatever_the_spelling():
    want = D1 + 5 * H
    for text in ("2026-01-01T05:00:00Z", "2026-01-01T05:00:00+00:00", "2026-01-01 05:00:00Z",
                 "2026-01-01T07:00:00+02:00", "2026-01-01T00:00:00-05:00", "2026-01-01T05:00:00.000000z",
                 "2026-01-01T05:00Z", "2026-01-01T07:00:00+0200", "2026-01-01T07:00:00+02",
                 "2026-01-01T05:00:00.0Z", "2026-01-01T05:00:00.000000000Z"):
        assert C.parse_time(text) == want, text
    assert C.parse_time("2026-01-01") == D1                       # a date is midnight UTC
    assert C.parse_time("2026-01-01Z") == D1                      # ... with or without the Z
    assert C.parse_time(dt.date(2026, 1, 1)) == D1
    assert C.parse_time(dt.datetime(2026, 1, 1, 5, tzinfo=dt.timezone.utc)) == want


def test_fractions_of_any_length_parse_without_the_interpreters_help():
    # datetime.fromisoformat on Python 3.10 refuses .5 and .25; the parser is its own.
    assert C.parse_time("2026-01-01T00:00:00.5Z") == D1 + 500_000
    assert C.parse_time("2026-01-01T00:00:00.25Z") == D1 + 250_000
    assert C.parse_time("2026-01-01T00:00:00.123456Z") == D1 + 123_456
    with pytest.raises(C.CoverError) as e:
        C.parse_time("2026-01-01T00:00:00.1234567Z")              # finer than a microsecond
    assert e.value.code == "bad_time" and "microsecond" in str(e.value)


def test_a_time_with_no_zone_is_refused_not_read_as_utc():
    with pytest.raises(C.CoverError) as e:
        C.parse_time("2026-01-01T05:00:00", "t0")
    assert e.value.code == "time_needs_zone" and "t0" in str(e.value) and "Z" in str(e.value)
    # A local time gets its offset; Z only for a time that already is UTC
    # (the earlier "Add Z (UTC) or an offset" sent a small model to append Z).
    assert "If it is a local time, add its offset" in str(e.value)
    assert "Add Z only if the time already is UTC" in str(e.value)
    with pytest.raises(C.CoverError) as e:
        C.parse_time(dt.datetime(2026, 1, 1, 5))
    assert e.value.code == "time_needs_zone"
    assert C.parse_time("2026-01-01T05:00:00Z")                   # control: with a zone it parses


@pytest.mark.parametrize("bad", ["yesterday", "2026-13-01", "2026-02-30", "2026-01-01T24:00:00Z",
                                 "2026-01-01T00:60:00Z", "", None, 1767225600, 1767225600.0,
                                 ["2026-01-01"], True])
def test_other_values_are_not_times(bad):
    with pytest.raises(C.CoverError) as e:
        C.parse_time(bad)
    assert e.value.code == "bad_time"


def test_format_round_trips_with_zero_three_or_six_fraction_digits():
    assert C.format_time(D1) == "2026-01-01T00:00:00Z"
    assert C.format_time(D1 + 1_500_000) == "2026-01-01T00:00:01.500Z"
    assert C.format_time(D1 + 1) == "2026-01-01T00:00:00.000001Z"
    shape = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d{3}|\.\d{6})?Z$")
    for us in (D1, D1 + 1, D1 + 250_000, D1 + 999_999, D3 + 86_399_999_999,
               C.parse_time("0001-01-01"), C.parse_time("9999-12-31T23:59:59.999999Z")):
        text = C.format_time(us)
        assert shape.match(text), text
        assert C.parse_time(text) == us
    with pytest.raises(C.CoverError) as e:
        C.format_time(C.parse_time("9999-12-31T23:59:59Z") + 10 * 1_000_000)
    assert e.value.code == "bad_time"


# ── interval sets ─────────────────────────────────────────────────────────

def test_union_merges_overlapping_and_touching_windows():
    assert C.union(((0, 10),), ((10, 20),)) == ((0, 20),)          # adjacent windows merge
    assert C.union(((0, 10), (30, 40)), ((5, 35),)) == ((0, 40),)
    assert C.union(((0, 10),), ((11, 20),)) == ((0, 10), (11, 20))  # a one-unit gap stays a gap


def test_subtract_and_intersect():
    a = ((0, 10), (20, 30), (40, 50))
    assert C.subtract(a, ((5, 25),)) == ((0, 5), (25, 30), (40, 50))
    assert C.subtract(a, ((0, 100),)) == ()
    assert C.subtract(a, ((10, 20), (30, 40))) == a                 # touching, nothing shared
    assert C.subtract(((0, 100),), ((10, 20), (30, 40), (90, 200))) == ((0, 10), (20, 30), (40, 90))
    assert C.intersect(a, ((5, 45),)) == ((5, 10), (20, 30), (40, 45))
    assert C.clip(a, 5, 45) == ((5, 10), (20, 30), (40, 45))


def test_interval_ops_agree_with_sets_of_integers():
    rnd = random.Random(11)

    def rand_set():
        cells = {i for i in range(60) if rnd.random() < 0.4}
        return cells, _as_intervals(cells)

    for _ in range(300):
        (sa, a), (sb, b) = rand_set(), rand_set()
        assert _cells(C.union(a, b)) == sa | sb
        assert _cells(C.subtract(a, b)) == sa - sb
        assert _cells(C.intersect(a, b)) == sa & sb
        for out in (C.union(a, b), C.subtract(a, b), C.intersect(a, b)):
            assert all(s < e for s, e in out)
            assert all(out[i][1] < out[i + 1][0] for i in range(len(out) - 1)), out   # disjoint, not touching


def _as_intervals(cells):
    out, run = [], None
    for i in sorted(cells):
        if run and run[1] == i:
            run[1] = i + 1
        else:
            run = [i, i + 1]
            out.append(run)
    return tuple((a, b) for a, b in out)


def _cells(ivs):
    return {i for s, e in ivs for i in range(s, e)}


# ── a cover as a writer sends it ──────────────────────────────────────────

def test_a_cover_is_normalized():
    c = cover("2026-01-01", "2026-01-02", ["e2", "e1", "e2", 7])
    assert (c.t0, c.t1, c.entities, c.provisional) == (D1, D2, ("e2", "e1", "7"), False)
    assert cover("2026-01-01", "2026-01-02", "all").entities is None
    assert c.as_dict() == {"t0": "2026-01-01T00:00:00Z", "t1": "2026-01-02T00:00:00Z",
                           "entities": ["e2", "e1", "7"], "provisional": False}


@pytest.mark.parametrize("raw,code", [
    ({"t0": "2026-01-02", "t1": "2026-01-01", "entities": "all"}, "bad_window"),
    ({"t0": "2026-01-01", "t1": "2026-01-01", "entities": "all"}, "bad_window"),
    ({"t0": "2026-01-01", "t1": "2026-01-02"}, "bad_entities"),              # entities is not optional
    ({"entities": "all"}, "bad_cover"),                                      # nor is the window, here
    ({"t0": "2026-01-01", "entities": "all"}, "bad_cover"),
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": []}, "bad_entities"),
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": "e1"}, "bad_entities"),
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": [1.5]}, "bad_entities"),
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": [True]}, "bad_entities"),
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": [""]}, "bad_entities"),
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["all"]}, "bad_entities"),   # the string, not a list
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["*"]}, "bad_entities"),
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["a\ud800"]}, "bad_entities"),  # not UTF-8
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": "all", "provisional": "no"}, "bad_cover"),
    ({"t0": "2026-01-01", "t1": "2026-01-02", "entities": "all", "final": True}, "bad_cover"),
    ({"t0": "2026-01-01T00:00:00", "t1": "2026-01-02", "entities": "all"}, "time_needs_zone"),
    ("2026-01-01", "bad_cover"),
])
def test_unusable_covers_are_refused_with_a_code(raw, code):
    with pytest.raises(C.CoverError) as e:
        C.normalize_cover(raw, now_us=NOW)
    assert e.value.code == code
    assert C.normalize_cover({"t0": "2026-01-01", "t1": "2026-01-02", "entities": "all"}, now_us=NOW)


def test_the_refusal_of_a_bare_string_says_what_to_send():
    with pytest.raises(C.CoverError) as e:
        cover("2026-01-01", "2026-01-02", "e1")
    assert '["e1"]' in str(e.value)
    with pytest.raises(C.CoverError) as e:
        cover("2026-01-01", "2026-01-02", ["all"])
    assert 'the string "all"' in str(e.value)


def test_more_entities_than_the_limit_is_refused_and_says_what_to_do(monkeypatch):
    monkeypatch.setattr(C, "MAX_ENTITIES_PER_COVER", 3)
    with pytest.raises(C.CoverError) as e:
        cover("2026-01-01", "2026-01-02", ["a", "b", "c", "d"])
    assert e.value.code == "too_many_entities"
    # The advice must not invite "all" for a fetch that had an entity filter.
    # Wording from the usability review (design/dataset-reuse.md §11): "Split
    # the call" sent models to split the batch too and land it twice; sending
    # the batch once with a list of covers was followed in 6 of 6 answers.
    msg = str(e.value)
    assert "Send the batch once" in msg and "list of covers" in msg and "3 ids each" in msg
    assert "only if" in msg and "Split" not in msg
    assert cover("2026-01-01", "2026-01-02", ["a", "b", "c"]).entities == ("a", "b", "c")


def test_an_entity_set_is_resolved_only_as_the_whole_value():
    sets = {"@hosts": ["h1", "h2"]}
    c = cover("2026-01-01", "2026-01-02", "@hosts", resolve_set=sets.__getitem__)
    assert c.entities == ("h1", "h2")
    with pytest.raises(C.CoverError) as e:                         # no resolver: not silently an id
        cover("2026-01-01", "2026-01-02", "@hosts")
    assert e.value.code == "bad_entities"
    # Inside a list it is an ordinary id (a handle such as "@alice").
    assert cover("2026-01-01", "2026-01-02", ["@alice", "bob"]).entities == ("@alice", "bob")


def test_provisional_is_tri_state_for_a_window_that_has_not_ended():
    future = {"t0": "2026-12-11", "t1": "2026-12-13", "entities": "all"}
    c = C.normalize_cover(future, now_us=NOW)                       # not said: cannot be final yet
    assert c.provisional is True and c.forced_provisional is True
    assert c.as_dict()["provisional_reason"] == "the window ends after the server's clock"
    said_final = C.normalize_cover({**future, "provisional": False}, now_us=NOW)
    assert said_final.provisional is False and said_final.forced_provisional is False   # a forecast, a schedule
    said_prov = C.normalize_cover({**future, "provisional": True}, now_us=NOW)
    assert said_prov.provisional is True and said_prov.forced_provisional is False
    done = C.normalize_cover({"t0": "2026-12-11", "t1": "2026-12-12", "entities": "all"}, now_us=NOW)
    assert done.provisional is False and done.forced_provisional is False    # t1 == now has ended


def test_the_clock_is_not_optional():
    with pytest.raises(TypeError):
        C.normalize_cover({"t0": "2026-01-01", "t1": "2026-01-02", "entities": "all"})


def test_one_write_may_carry_several_covers(monkeypatch):
    one = {"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["e1"]}
    two = {"t0": "2026-01-02", "t1": "2026-01-03", "entities": ["e2"]}
    assert [c.entities for c in C.normalize_covers(one, now_us=NOW)] == [("e1",)]
    assert [c.entities for c in C.normalize_covers([one, two], now_us=NOW)] == [("e1",), ("e2",)]
    assert C.normalize_covers(None, now_us=NOW) == []
    with pytest.raises(C.CoverError) as e:
        C.normalize_covers([], now_us=NOW)
    assert e.value.code == "bad_cover"
    monkeypatch.setattr(C, "MAX_COVERS_PER_WRITE", 2)
    with pytest.raises(C.CoverError) as e:
        C.normalize_covers([one, two, one], now_us=NOW)
    assert e.value.code == "bad_cover" and "2" in str(e.value)


def test_a_missing_item_sent_as_a_cover_is_refused_with_the_covers_to_send():
    # Round-3 usability: haiku copied dataset_search's missing items
    # ({entities, windows}) into cover in 3 of 3 answers.  The refusal names
    # the covers to send, and those covers are accepted (the seam).
    item = {"entities": ["web-03", "web-04"],
            "windows": [["2026-12-01T00:00:00Z", "2026-12-03T00:00:00Z"],
                        ["2026-12-04T00:00:00Z", "2026-12-05T00:00:00Z"]]}
    with pytest.raises(C.CoverError) as e:
        C.normalize_covers([item], now_us=NOW)
    msg = str(e.value)
    assert e.value.code == "bad_cover" and "Send one cover per window" in msg
    suggested = json.loads(msg[msg.index("["):msg.rindex("]") + 1])
    covers = C.normalize_covers(suggested, now_us=NOW)
    assert [c.entities for c in covers] == [("web-03", "web-04"), ("web-03", "web-04")]
    # Another unknown field keeps the general message.
    with pytest.raises(C.CoverError) as e:
        C.normalize_covers({"t0": "2026-01-01", "t1": "2026-01-02", "entities": "all", "x": 1}, now_us=NOW)
    assert "unknown field(s) ['x']" in str(e.value)


# ── a cover's shape follows the dataset's columns ─────────────────────────

def test_a_dataset_with_no_time_column_takes_covers_with_no_window():
    c = C.normalize_cover({"entities": ["a", "b"]}, now_us=NOW, has_time=False)
    assert c.timeless and c.entities == ("a", "b") and c.provisional is False
    assert c.as_dict() == {"entities": ["a", "b"], "provisional": False}
    with pytest.raises(C.CoverError) as e:
        C.normalize_cover({"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["a"]},
                          now_us=NOW, has_time=False)
    assert e.value.code == "bad_cover" and "no time column" in str(e.value)
    state = cov(c)
    got = C.answer(state, *C.EVER, ["a", "b", "z"], timeless=True)
    assert got["covered"] == [{"entities": ["a", "b"]}] and got["missing"] == [{"entities": ["z"]}]
    assert got["covered_fraction"] == pytest.approx(2 / 3, abs=1e-6)
    snapshot = C.normalize_cover({"entities": "all"}, now_us=NOW, has_time=False)
    state.apply(snapshot)
    assert C.answer(state, *C.EVER, ["z"], timeless=True)["missing"] == []


def test_a_dataset_with_no_entity_column_takes_covers_with_no_entities():
    c = C.normalize_cover({"t0": "2026-01-01", "t1": "2026-01-02"}, now_us=NOW, has_entities=False)
    assert c.entities is None and c.as_dict() == {
        "t0": "2026-01-01T00:00:00Z", "t1": "2026-01-02T00:00:00Z", "provisional": False}
    assert C.normalize_cover({"t0": "2026-01-01", "t1": "2026-01-02", "entities": "all"},
                             now_us=NOW, has_entities=False).entities is None
    with pytest.raises(C.CoverError) as e:
        C.normalize_cover({"t0": "2026-01-01", "t1": "2026-01-02", "entities": ["a"]},
                          now_us=NOW, has_entities=False)
    assert e.value.code == "bad_cover" and "no entity column" in str(e.value)


def test_a_dataset_with_neither_takes_the_snapshot_cover():
    for raw in ({}, {"entities": "all"}):
        c = C.normalize_cover(raw, now_us=NOW, has_time=False, has_entities=False)
        assert c.timeless and c.entities is None
    state = cov(C.normalize_cover({}, now_us=NOW, has_time=False, has_entities=False))
    assert C.answer(state, *C.EVER, None, timeless=True)["covered_fraction"] == 1


# ── the request's tests, at the level of the rules ────────────────────────

def test_t5_missing_is_the_uncovered_part_grouped_by_entities():
    c = cov(cover("2026-01-01", "2026-01-02", ["e1", "e2"]))
    got = ask(c, "2026-01-01", "2026-01-03", ["e1", "e2", "e3"])
    assert items(got["missing"]) == [
        ("2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z", ("e3",)),
        ("2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z", ("e1", "e2")),
    ]
    assert items(got["covered"]) == [("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", ("e1", "e2"))]
    assert got["covered_fraction"] == pytest.approx(2 / 6, abs=1e-6)
    assert got["provisional"] == [] and "truncated" not in got
    # The shape a script loops over: one group per entity list, its windows inside.
    assert {tuple(g["entities"]): g["windows"] for g in got["missing"]} == {
        ("e1", "e2"): [["2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z"]],
        ("e3",): [["2026-01-01T00:00:00Z", "2026-01-03T00:00:00Z"]]}


def test_t6_a_cover_with_no_rows_counts():
    # Coverage knows nothing about rows: e9 is covered because the writer said so.
    c = cov(cover("2026-01-01", "2026-01-02", ["e9"]))
    assert ask(c, "2026-01-01", "2026-01-02", ["e9"])["missing"] == []
    assert ask(c, "2026-01-01", "2026-01-02", ["e8"])["missing"] != []        # control


def test_t7_provisional_is_missing_until_a_final_cover_replaces_it():
    c = cov(cover("2026-01-02", "2026-01-03", ["e1", "e2"], provisional=True))
    got = ask(c, "2026-01-02", "2026-01-03", ["e1", "e2"])
    assert items(got["missing"]) == [("2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z", ("e1", "e2"))]
    assert items(got["provisional"]) == items(got["missing"])                 # held, but not final
    assert got["covered"] == [] and got["covered_fraction"] == 0
    c.apply(cover("2026-01-02", "2026-01-03", ["e1", "e2"], provisional=False))
    got = ask(c, "2026-01-02", "2026-01-03", ["e1", "e2"])
    assert got["missing"] == [] and got["provisional"] == [] and got["covered_fraction"] == 1


# ── the latest write decides ──────────────────────────────────────────────

def test_a_provisional_cover_after_a_final_one_makes_the_region_missing_again():
    # A slow provisional fetch that lands after the final one overwrote the
    # final rows; a cover that still said "done" would hide that for ever.
    c = cov(cover("2026-01-01", "2026-01-03", ["e1"]),
            cover("2026-01-02", "2026-01-03", ["e1"], provisional=True))
    got = ask(c, "2026-01-01", "2026-01-03", ["e1"])
    assert items(got["missing"]) == [("2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z", ("e1",))]
    assert items(got["covered"]) == [("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", ("e1",))]


def test_adjacent_covers_merge_and_a_closed_day_leaves_a_gap():
    c = cov(cover("2026-01-01", "2026-01-02", ["e1"]), cover("2026-01-02", "2026-01-03", ["e1"]))
    assert c.final["e1"] == ((D1, D3),)
    assert ask(c, "2026-01-01", "2026-01-03", ["e1"])["missing"] == []
    # A writer that means a closed day (t1 = 23:59:59) leaves the last second uncovered.
    closed = cov(cover("2026-01-01", "2026-01-01T23:59:59Z", ["e1"]))
    assert items(ask(closed, "2026-01-01", "2026-01-02", ["e1"])["missing"]) == [
        ("2026-01-01T23:59:59Z", "2026-01-02T00:00:00Z", ("e1",))]


def test_a_cover_that_runs_backwards_never_reaches_the_state():
    c = C.Coverage()
    with pytest.raises(C.CoverError) as e:
        c.apply(C.Cover(D2, D1, ("e1",)))
    assert e.value.code == "bad_window" and c.is_empty()


# ── "all" ─────────────────────────────────────────────────────────────────

def test_all_covers_every_entity_including_ones_never_named():
    c = cov(cover("2026-01-01", "2026-01-02", "all"))
    assert ask(c, "2026-01-01", "2026-01-02", ["never_seen", "e1"])["missing"] == []
    assert ask(c, "2026-01-01", "2026-01-02", "all")["missing"] == []
    assert c.entity_count() == 0                                   # nothing stored per entity


def test_a_request_for_all_is_answered_only_by_all_covers():
    c = cov(cover("2026-01-01", "2026-01-02", ["e1", "e2"]))
    got = ask(c, "2026-01-01", "2026-01-02", "all")
    assert items(got["missing"]) == [("2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z", "all")]
    assert got["covered_fraction"] == 0


def test_provisional_for_one_entity_inside_an_all_cover_and_back():
    c = cov(cover("2026-01-01", "2026-01-03", "all"),
            cover("2026-01-02", "2026-01-03", ["e1"], provisional=True))
    got = ask(c, "2026-01-01", "2026-01-03", ["e1", "e2"])
    assert items(got["missing"]) == [("2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z", ("e1",))]
    assert c.prov == {"e1": ((D2, D3),)}
    c.apply(cover("2026-01-02", "2026-01-03", ["e1"]))             # final again, for e1 alone
    assert ask(c, "2026-01-01", "2026-01-03", ["e1", "e2"])["missing"] == []
    assert c.prov == {}


def test_a_final_all_cover_replaces_what_was_said_per_entity():
    c = cov(cover("2026-01-01", "2026-01-02", ["e1"]),
            cover("2026-01-01", "2026-01-02", ["e2"], provisional=True),
            cover("2026-01-01", "2026-01-02", "all"))
    assert (c.star, c.final, c.prov) == (((D1, D2),), {}, {})
    assert ask(c, "2026-01-01", "2026-01-02", ["e1", "e2", "e3"])["missing"] == []


def test_a_provisional_all_cover_makes_every_entity_missing_there():
    c = cov(cover("2026-01-01", "2026-01-03", ["e1"]),
            cover("2026-01-01", "2026-01-03", "all"),
            cover("2026-01-02", "2026-01-03", "all", provisional=True))
    got = ask(c, "2026-01-01", "2026-01-03", ["e1", "e7"])
    assert items(got["missing"]) == [("2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z", ("e1", "e7"))]
    assert items(got["provisional"]) == items(got["missing"])
    c.apply(cover("2026-01-02", "2026-01-03", ["e1"]))             # e1 refetched alone
    got = ask(c, "2026-01-01", "2026-01-03", ["e1", "e7"])
    assert items(got["missing"]) == [("2026-01-02T00:00:00Z", "2026-01-03T00:00:00Z", ("e7",))]


# ── against a slow model ──────────────────────────────────────────────────

def test_random_covers_agree_with_a_cell_by_cell_model():
    """State per (entity, hour) = the last cover that touched the cell."""
    rnd = random.Random(20261212)
    names = [f"e{i}" for i in range(6)]
    for _ in range(120):
        cells = {}                     # (entity, hour) -> "final" | "prov"
        star = {}                      # hour -> state of the last all-cover
        c = C.Coverage()
        log = []
        for _seq in range(rnd.randint(1, 25)):
            h0 = rnd.randrange(0, 46)
            h1 = h0 + rnd.randint(1, 48 - h0)
            ents = "all" if rnd.random() < 0.25 else rnd.sample(names, rnd.randint(1, 4))
            prov = rnd.random() < 0.4
            cv = C.Cover(D1 + h0 * H, D1 + h1 * H, None if ents == "all" else tuple(ents), prov)
            log.append(cv)
            c.apply(cv)
            for h in range(h0, h1):
                if ents == "all":
                    star[h] = "prov" if prov else "final"
                    for e in names:
                        cells.pop((e, h), None)
                else:
                    for e in ents:
                        cells[(e, h)] = "prov" if prov else "final"
        probe = names + ["never_named"]
        for e in probe:
            want_final = {h for h in range(48) if cells.get((e, h), star.get(h)) == "final"}
            want_prov = {h for h in range(48) if cells.get((e, h), star.get(h)) == "prov"}
            assert {(s - D1) // H for s, t in c.final_for(e) for s in range(s, t, H)} == want_final, (e, log)
            assert {(s - D1) // H for s, t in c.provisional_for(e) for s in range(s, t, H)} == want_prov, (e, log)
        # the stored form reads back to the same answers, and replay rebuilds it
        again = C.Coverage.from_json(json.loads(json.dumps(c.to_json())))
        rebuilt = C.replay(log)
        for e in probe:
            assert again.final_for(e) == c.final_for(e) == rebuilt.final_for(e)
            assert again.provisional_for(e) == c.provisional_for(e)
        assert json.dumps(again.to_json()) == json.dumps(c.to_json())
        # answer() is consistent with the per-entity sets, in every list
        got = C.answer(c, D1, D1 + 48 * H, probe)
        held = sum(C.duration(c.final_for(e)) for e in probe)
        assert got["covered_fraction"] == pytest.approx(held / (48 * H * len(probe)), abs=1e-6)
        for name, fn in (("covered", c.final_for), ("provisional", c.provisional_for)):
            per = {}
            for g in got[name]:
                for e in g["entities"]:
                    per[e] = tuple((C.parse_time(a), C.parse_time(b)) for a, b in g["windows"])
            assert per == {e: fn(e) for e in probe if fn(e)}, name
        # held() shows the same state without being asked for entities
        # ... read as documented: an entry naming e takes precedence over "all".
        shown = C.held(c, D1, D1 + 48 * H)

        def windows_of(groups, e):
            out = ()
            for g in groups:
                if g["entities"] == e or (e != "all" and e in g["entities"]):
                    out = C.union(out, tuple((C.parse_time(a), C.parse_time(b)) for a, b in g["windows"]))
            return out

        for e in names:
            got_e = C.union(windows_of(shown["covered"], e),
                            C.subtract(windows_of(shown["covered"], "all"),
                                       windows_of(shown["provisional"], e)))
            assert got_e == c.final_for(e), (e, shown)


def test_the_stored_form_does_not_depend_on_the_order_entities_were_named():
    a = cov(cover("2026-01-01", "2026-01-02", ["x", "y", "z"]), cover("2026-01-02", "2026-01-03", ["q"]))
    b = cov(cover("2026-01-02", "2026-01-03", ["q"]), cover("2026-01-01", "2026-01-02", ["z", "x", "y"]))
    assert json.dumps(a.to_json()) == json.dumps(b.to_json())


@pytest.mark.parametrize("bad", [
    None, [], {"v": 1}, {"v": 2, "star": [[5, 1]]}, {"v": 2, "star": [[0, 5], [3, 9]]},
    {"v": 2, "star": [[0, "x"]]}, {"v": 2, "final": [{"entities": ["a"], "iv": [[0, 5], [5, 9]]}]},
    {"v": 2, "final": [{"entities": "a", "iv": [[0, 5]]}]}, {"v": 2, "final": "x"},
])
def test_an_unreadable_stored_form_is_a_cover_error_not_a_crash(bad):
    with pytest.raises(C.CoverError) as e:
        C.Coverage.from_json(bad)
    assert e.value.code == "bad_coverage"
    assert C.Coverage.from_json({"v": 2}).is_empty()               # control: the empty form reads


# ── size, limits, display ─────────────────────────────────────────────────

def test_entities_that_share_windows_are_stored_and_reported_once():
    ents = [f"e{i:04d}" for i in range(1000)]
    c = cov(*(cover(f"2026-01-0{d}", f"2026-01-0{d + 1}", ents) for d in (1, 2, 3)))
    stored = c.to_json()
    assert len(stored["final"]) == 1 and len(stored["final"][0]["entities"]) == 1000
    assert len(json.dumps(stored)) < 12_000
    got = C.answer(c, D1, D4 + 24 * H, ents)
    assert len(got["missing"]) == 1 and len(got["missing"][0]["entities"]) == 1000


def test_a_reply_names_each_entity_list_once_however_many_windows_it_has():
    # Review round 2: 10,000 entities covered on alternate days of a year came
    # back as 366 items repeating the id list, 40 MB.  Grouped it is one list.
    ents = [f"entity-{i:05d}" for i in range(10_000)]
    c = C.Coverage()
    for d in range(0, 366, 2):
        c.apply(C.Cover(D1 + d * 24 * H, D1 + (d + 1) * 24 * H, tuple(ents)))
    got = C.answer(c, D1, D1 + 366 * 24 * H, ents)
    assert len(got["missing"]) == 1 and len(got["missing"][0]["windows"]) == 183
    assert len(got["covered"]) == 1 and len(got["covered"][0]["windows"]) == 183
    assert "truncated" not in got
    assert len(json.dumps(got)) < 400_000


def test_replies_are_capped_on_groups_ids_and_windows_and_say_so():
    c = C.Coverage()
    ents = [f"e{i}" for i in range(40)]
    for i, e in enumerate(ents):                                    # every entity its own window
        c.apply(C.Cover(D1 + i * H, D1 + (i + 1) * H, (e,)))
    got = C.answer(c, D1, D3, ents, max_groups=10)
    assert len(got["covered"]) == 10 and got["covered_groups"] == 40 and got["truncated"] is True
    full = C.answer(c, D1, D3, ents)
    assert len(full["covered"]) == 40 and "truncated" not in full
    few_ids = C.answer(c, D1, D3, ents, max_ids=5)
    assert sum(len(g["entities"]) for g in few_ids["covered"]) == 5 and few_ids["truncated"] is True
    assert len(few_ids["covered"]) == 5 and all(g["entities"] for g in few_ids["covered"])   # no empty groups
    one = C.Coverage()
    for i in range(30):
        one.apply(C.Cover(D1 + 2 * i * H, D1 + (2 * i + 1) * H, ("e",)))
    cut = C.answer(one, D1, D4, ["e"], max_windows=7)
    assert len(cut["covered"][0]["windows"]) == 7 and cut["covered"][0]["windows_total"] == 30
    assert cut["truncated"] is True


def test_covered_fraction_never_rounds_up_to_one():
    c = cov(cover("2026-01-01", "2026-01-30T23:59:59Z", ["e1"]))
    got = ask(c, "2026-01-01", "2026-01-31", ["e1"])
    assert got["missing"] != [] and got["covered_fraction"] < 1.0
    assert got["covered_fraction"] == 0.999999
    assert ask(cov(cover("2026-01-01", "2026-01-31", ["e1"])), "2026-01-01", "2026-01-31",
               ["e1"])["covered_fraction"] == 1.0                  # control


def test_a_question_about_nothing_is_refused_not_a_division_by_zero():
    c = cov(cover("2026-01-01", "2026-01-02", ["e1"]))
    with pytest.raises(C.CoverError) as e:
        C.answer(c, D1, D1, ["e1"])
    assert e.value.code == "bad_window"
    with pytest.raises(C.CoverError) as e:
        C.answer(c, D1, D2, [])
    assert e.value.code == "bad_entities"


def test_tracked_entities_are_bounded(monkeypatch):
    monkeypatch.setattr(C, "MAX_TRACKED_ENTITIES", 5)
    c = cov(cover("2026-01-01", "2026-01-02", ["a", "b", "c", "d"]))
    c.apply(cover("2026-01-02", "2026-01-03", ["a", "b", "e"]))    # 5 distinct: allowed
    with pytest.raises(C.CoverError) as e:
        c.apply(cover("2026-01-02", "2026-01-03", ["f"]))
    assert e.value.code == "too_many_entities" and "only if" in str(e.value)
    assert "f" not in c.final                                       # refused before any change
    c.apply(cover("2026-01-03", "2026-01-04", "all"))               # "all" is always accepted


def test_stored_windows_are_bounded_and_a_refused_write_changes_nothing(monkeypatch):
    monkeypatch.setattr(C, "MAX_STORED_WINDOWS", 6)
    c = C.Coverage()
    for i in range(6):                                              # six entities, six distinct windows
        c.apply(C.Cover(D1 + 2 * i * H, D1 + (2 * i + 1) * H, (f"e{i}",)))
    before = json.dumps(c.to_json())
    with pytest.raises(C.CoverError) as e:
        c.apply(C.Cover(D3, D3 + H, ("e9",)))
    assert e.value.code == "coverage_too_fragmented"
    assert json.dumps(c.to_json()) == before
    c.apply(C.Cover(D1, D1 + H, ("e9",)))                           # shares e0's window: no new one


def test_describe_lists_final_and_provisional_covers():
    c = cov(cover("2026-01-01", "2026-01-03", "all"),
            cover("2026-01-02", "2026-01-03", ["e1"], provisional=True),
            cover("2026-01-03", "2026-01-04", ["e1", "e2"]))
    d = C.describe(c)
    got = sorted((w[0][:10], w[1][:10], x["entities"] if x["entities"] == "all"
                  else tuple(x["entities"]), x["provisional"])
                 for x in d["covers"] for w in x["windows"])
    assert got == [("2026-01-01", "2026-01-03", "all", False),
                   ("2026-01-02", "2026-01-03", ("e1",), True),
                   ("2026-01-03", "2026-01-04", ("e1", "e2"), False)]
    assert d["entities_named"] == 2 and "truncated" not in d
    assert C.describe(C.Coverage()) == {"covers": [], "entities_named": 0}


def test_held_shows_what_is_there_without_naming_entities():
    c = cov(cover("2026-01-01", "2026-01-03", ["e1", "e2"]),
            cover("2026-01-02", "2026-01-03", ["e3"], provisional=True))
    got = C.held(c, D1, D2)                                         # clipped to the first day
    assert got == {"covered": [{"entities": ["e1", "e2"],
                                "windows": [["2026-01-01T00:00:00Z", "2026-01-02T00:00:00Z"]]}],
                   "provisional": []}
    whole = C.held(c, None, None)
    assert [g["entities"] for g in whole["provisional"]] == [["e3"]]
