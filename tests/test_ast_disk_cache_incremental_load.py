"""The AST disk cache must be parsed entry by entry, not in one json.load.

Stall dump 2026-11-28 (second): the event loop was starved for >4 s while a
background thread sat in json.load of a 343 MB cache.  One C-level decode
call holds the GIL for its whole duration.
"""

import gzip
import json

import pytest

from app.utils.ast_parser import disk_cache as dc


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    return str(tmp_path / "proj")


def _entries(n):
    return {
        f"/p/f{i}.py": {"mtime": 1.5 + i, "size": i,
                        "ast": {"nodes": [{"n": "x,}{:\"é", "k": [i, None, True]}]}}
        for i in range(n)
    }


def test_round_trip_matches_what_was_saved(project):
    entries = _entries(50)
    dc.save_cache(project, entries)
    assert dc.load_cache(project) == entries


def test_load_never_decodes_the_whole_document_in_one_call(project, monkeypatch):
    entries = _entries(40)
    dc.save_cache(project, entries)

    def boom(*a, **k):
        raise AssertionError("whole-document json parse used")

    monkeypatch.setattr(dc.json, "load", boom)
    monkeypatch.setattr(dc.json, "loads", boom)
    calls = []
    real = dc._raw_decode
    monkeypatch.setattr(dc, "_raw_decode", lambda s, i: (calls.append(i), real(s, i))[1])

    assert dc.load_cache(project) == entries
    # one decode per path and one per entry, plus the top-level keys
    assert len(calls) >= 2 * len(entries)


def test_whitespace_extra_keys_and_key_order(project):
    doc = {"files": {"/a": {"mtime": 1, "size": 2, "ast": {}}},
           "extra": [1, {"files": 3}], "version": dc.CACHE_VERSION}
    with gzip.open(dc._cache_path(project), "wt", encoding="utf-8") as f:
        json.dump(doc, f, indent=2)
    assert dc.load_cache(project) == doc["files"]


@pytest.mark.parametrize("mutate", [
    lambda t: t[: len(t) // 2],                          # truncated
    lambda t: t.replace('"version":%d' % dc.CACHE_VERSION, '"version":99'),  # other version
    lambda t: "[1,2]",                                   # not an object
])
def test_bad_cache_yields_empty(project, mutate):
    dc.save_cache(project, _entries(5))
    path = dc._cache_path(project)
    text = gzip.open(path, "rt", encoding="utf-8").read()
    mutated = mutate(text)
    assert mutated != text, "the mutation must change the file"
    with gzip.open(path, "wt", encoding="utf-8") as f:
        f.write(mutated)
    assert dc.load_cache(project) == {}
