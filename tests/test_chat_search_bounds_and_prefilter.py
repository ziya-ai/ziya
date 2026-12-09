"""
Chat search: the response is bounded whatever the query, and files that
cannot contain the query are not parsed.

Report of 2026-12-08: the browser tab died during a sidebar search with the
JS heap at 3.4-3.6 GB of a 4.2 GB limit.  Measured against the running
server on a 486 MB / 1,831-chat project:

    q="e"    34 s   730 MB of JSON   26.7 million highlight positions
    q="the"   8 s    40 MB of JSON    1.26 million highlight positions

Every occurrence in every message was returned as its own object.  A search
fires 300 ms after a keystroke, so a pause after the first letter or two
requested exactly that.

Separately, a full pass cost 6-9 s even for a query with one hit, because
the trigram filter passes any large chat for ordinary English words and
each passing file was JSON-parsed and regex-scanned (about 120 MB/s).  A
lower-case-and-find over the decrypted bytes runs at over 2 GB/s and rules
most of them out first.  That filter must never drop a chat that matches,
which is what TestPrefilterEquivalence checks.

Each debounced keystroke also started a scan that ran to completion after
the browser had stopped waiting for it; TestCancellation covers ending one.
"""

import json
import os
import re
import time
from unittest.mock import patch

import pytest

from app.storage import chat_search as cs
from app.storage.chat_search import search_chats


@pytest.fixture
def home(tmp_path, monkeypatch):
    # The trigram index would hide the raw-bytes filter; test it alone.
    monkeypatch.setenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", "1")
    h = tmp_path / ".ziya"
    (h / "projects" / "p1" / "chats").mkdir(parents=True)
    return h


def _write(home, chat_id, messages, title="Untitled", ensure_ascii=True,
           pid="p1", last=1000):
    d = home / "projects" / pid / "chats"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{chat_id}.json").write_text(json.dumps({
        "id": chat_id, "title": title, "lastActiveAt": last,
        "messages": [{"role": "human", "content": m, "_timestamp": 1}
                     for m in messages],
    }, ensure_ascii=ensure_ascii), encoding="utf-8")


class TestBoundedMatches:
    def test_occurrences_are_capped_and_few_positions_kept(self, home):
        _write(home, "dense", ["e" * 10_000])
        r = search_chats(home, "p1", "e")
        assert len(r) == 1
        m = r[0]["matches"][0]
        assert m["occurrences"] == cs.MAX_OCCURRENCES_PER_MESSAGE
        assert len(m["highlightPositions"]) == cs.WIRE_HIGHLIGHTS
        assert m["highlightPositions"][0] == {"start": 0, "length": 1}

    def test_a_dense_message_stays_small_on_the_wire(self, home):
        _write(home, "dense", ["e" * 200_000] * 5)
        body = json.dumps(search_chats(home, "p1", "e"))
        # Unbounded, this was 200,000 position objects per message.
        assert len(body) < 20_000

    def test_score_reads_the_capped_count(self, home):
        _write(home, "dense", ["x", "x", "foo " * 30])
        r = search_chats(home, "p1", "foo")[0]
        assert r["matches"][0]["occurrences"] == 30
        assert len(r["matches"][0]["highlightPositions"]) == cs.WIRE_HIGHLIGHTS
        expected = 30 * (cs.TF_K1 + 1) / (30 + cs.TF_K1)
        assert r["relevanceScore"] == pytest.approx(expected)
        # Not the score five occurrences would give.
        assert r["relevanceScore"] > 5 * (cs.TF_K1 + 1) / (5 + cs.TF_K1) + 0.2

    def test_sparse_message_is_unchanged(self, home):
        _write(home, "c", ["an outlook on outlook"])
        m = search_chats(home, "p1", "outlook")[0]["matches"][0]
        assert m["occurrences"] == 2
        assert [p["start"] for p in m["highlightPositions"]] == [3, 14]


class TestLimits:
    def _corpus(self, home):
        for i in range(12):
            _write(home, f"c{i:02d}", ["needle here"] * (i + 1), last=1000 + i)

    def test_limit_keeps_the_best_and_reports_the_total(self, home):
        self._corpus(home)
        stats = {}
        full = search_chats(home, "p1", "needle", sort="newest")
        r = search_chats(home, "p1", "needle", sort="newest", limit=5, stats=stats)
        assert stats["total"] == 12
        assert [x["conversationId"] for x in r] == \
            [x["conversationId"] for x in full[:5]]
        assert r[0]["conversationId"] == "c11"

    def test_matches_per_chat_capped_but_counted(self, home):
        self._corpus(home)
        r = search_chats(home, "p1", "needle", sort="newest",
                         max_matches_per_chat=3)
        top = r[0]
        assert len(top["matches"]) == 3
        assert top["totalMatches"] == 12
        assert [m["messageIndex"] for m in top["matches"]] == [0, 1, 2]

    def test_no_limit_by_default(self, home):
        self._corpus(home)
        r = search_chats(home, "p1", "needle")
        assert len(r) == 12
        assert max(len(x["matches"]) for x in r) == 12


class TestRawPrefilter:
    def _count_parses(self, monkeypatch):
        import app.utils.background_pace as pace
        real, parsed = pace.loads, []
        monkeypatch.setattr(pace, "loads",
                            lambda raw: parsed.append(1) or real(raw))
        return parsed

    def test_file_without_the_term_is_not_parsed(self, home, monkeypatch):
        # Every trigram of "renderer" and "death" is present, the words are not.
        _write(home, "noise", ["render the rerender; ender ere", "deaf eat bath"])
        _write(home, "hit", ["RENDERER\n death here"])
        parsed = self._count_parses(monkeypatch)
        r = search_chats(home, "p1", "renderer death")
        assert [x["conversationId"] for x in r] == ["hit"]
        assert len(parsed) == 1

    def test_without_the_filter_both_are_parsed(self, home, monkeypatch):
        # Control: the count above is the filter's doing.
        _write(home, "noise", ["render the rerender; ender ere", "deaf eat bath"])
        _write(home, "hit", ["RENDERER\n death here"])
        monkeypatch.setattr(cs, "_raw_may_match", lambda raw, flt: True)
        parsed = self._count_parses(monkeypatch)
        r = search_chats(home, "p1", "renderer death")
        assert [x["conversationId"] for x in r] == ["hit"]
        assert len(parsed) == 2

    def test_needles(self):
        assert cs.raw_needles("Renderer  DEATH") == [b"renderer", b"death"]
        assert cs.raw_needles('foo.bar("x")') == [b"foo"]
        assert cs.raw_needles("\u23f1\ufe0f STALL") == [b"stall"]
        assert cs.raw_needles("\u212aelvin") == [b"kelvin"]
        assert cs.raw_needles("!!! ??") == []
        assert cs.raw_needles("") == []

    def test_no_needles_means_no_filter(self):
        assert cs._raw_may_match(b'{"a":1}', cs.raw_filter("!!")) is True

    def test_non_utf8_or_non_object_input_is_never_skipped(self):
        flt = cs.raw_filter("zzz")
        assert cs._raw_may_match('{"a":"x"}'.encode("utf-16"), flt) is True
        assert cs._raw_may_match('{"a":"x"}'.encode("utf-16-le"), flt) is True
        assert cs._raw_may_match(b' {"a":"x"}', flt) is True
        assert cs._raw_may_match('{"a":"x"}', flt) is True
        assert cs._raw_may_match(b'{"a":"x"}', flt) is False

    def test_words_present_but_not_adjacent_are_not_parsed(self, home, monkeypatch):
        _write(home, "apart", ["chat about the index", "then a search"])
        _write(home, "hit", ["the chat\n  Search index"])
        parsed = self._count_parses(monkeypatch)
        r = search_chats(home, "p1", "chat search index")
        assert [x["conversationId"] for x in r] == ["hit"]
        assert len(parsed) == 1

    def test_pairs_use_the_ends_of_each_word(self):
        adjacent = [a.pattern for a, _, _ in cs.raw_pairs('foo.bar baz("x") qux')]
        # bar|baz are adjacent; `baz("x")` ends in punctuation, so no pair
        # is formed with qux.
        assert len(adjacent) == 1
        assert adjacent[0].startswith(b"bar") and adjacent[0].endswith(b"baz")

    def test_phrase_across_two_text_blocks_is_not_skipped(self):
        raw = json.dumps({"id": "c", "messages": [{"content": [
            {"type": "text", "text": "the renderer \n"},
            {"type": "image", "source": "x"},
            {"type": "text", "text": "\tdeath"}]}]}).encode()
        assert cs._raw_may_match(raw, cs.raw_filter("renderer death")) is True
        # Control: the same words inside strings, not at their ends.
        raw = json.dumps({"id": "c", "messages": [{"content": [
            {"type": "text", "text": "the renderer is"},
            {"type": "text", "text": "a death"}]}]}).encode()
        assert cs._raw_may_match(raw, cs.raw_filter("renderer death")) is False


# Queries x documents covering each way text differs between a message and
# the bytes of its file: JSON escapes, \\u escapes, case, whitespace runs,
# block-list content, titles, and the non-ASCII characters re.IGNORECASE
# equates with ASCII letters.
_DOCS = {
    "plain": (["the renderer death report"], "t"),
    "upper": (["RENDERER   DEATH"], "t"),
    "newline": (["renderer\n\tdeath"], "t"),
    "quotes": (['say "renderer" then \\death\\ ok'], "t"),
    "title_only": (["nothing"], "Renderer Death"),
    "blocks": ([[{"type": "text", "text": "renderer"},
                 {"type": "text", "text": "death"}]], "t"),
    "blocks_ws": ([[{"type": "text", "text": "a renderer \n"},
                    {"type": "image"}, {"type": "text", "text": ""},
                    {"type": "text", "text": "\t death b"}]], "t"),
    "blocks_apart": ([[{"type": "text", "text": "renderer x"},
                       {"type": "text", "text": "death"}]], "t"),
    "spaces": (["renderer\u00a0death one\u2028two three\x0bfour "
                "five\x1csix seven\r\n\teight nine\u3000ten"], "t"),
    "escape_lookalike": (["foo\\next and foo\next"], "t"),
    "kelvin": (["\u212aelvin scale and \u017ftall \u0130stanbul d\u0131g"], "t"),
    "ascii_k": (["kelvin scale and stall istanbul dig"], "t"),
    "emoji": (["\u23f1\ufe0f  STALL warning caf\u00e9"], "t"),
    "code": (['foo.bar("x") and a/b_c-d'], "t"),
    "greek": (["\u03a3\u03af\u03c3\u03c5\u03c6\u03bf\u03c2 final \u03c2"], "t"),
    "unrelated": (["lorem ipsum dolor"], "t"),
}
_QUERIES = [
    "renderer death", "RENDERER", "death", "renderer\tdeath", '"renderer"',
    "\\death\\", "kelvin", "Kelvin", "\u212aelvin", "stall", "\u23f1\ufe0f STALL",
    "istanbul", "ISTANBUL", "\u0130stanbul", "dig", "d\u0131g", "caf\u00e9", "CAF\u00c9",
    'foo.bar("x")', "a/b_c-d", "b_c", "\u03c3\u03af\u03c3\u03c5\u03c6\u03bf\u03c2", "\u03c3", "e", "th",
    "lorem  ipsum", "zzzz", "one two", "three four", "five six",
    "seven eight", "nine ten", "foo next", "foo ext", "scale and stall",
    "and \u017ftall", "report t", "death report", "renderer x death",
    '"renderer" then', "then \\death\\ ok", "a/b_c-d and",
]


class TestPrefilterEquivalence:
    @pytest.mark.parametrize("ensure_ascii", [True, False])
    def test_same_results_with_and_without_the_filter(self, home, monkeypatch,
                                                      ensure_ascii):
        for cid, (messages, title) in _DOCS.items():
            _write(home, cid, messages, title=title, ensure_ascii=ensure_ascii)

        def run(q, case_sensitive):
            return sorted(
                (r["conversationId"], r["totalMatches"], r["relevanceScore"])
                for r in search_chats(home, "p1", q, case_sensitive=case_sensitive))

        skipped = []
        real = cs._raw_may_match

        def spy(raw, needles):
            ok = real(raw, needles)
            if not ok:
                skipped.append(1)
            return ok

        hits = 0
        for q in _QUERIES:
            for case_sensitive in (False, True):
                monkeypatch.setattr(cs, "_raw_may_match", spy)
                filtered = run(q, case_sensitive)
                monkeypatch.setattr(cs, "_raw_may_match", lambda raw, flt: True)
                unfiltered = run(q, case_sensitive)
                assert filtered == unfiltered, (q, case_sensitive)
                hits += len(filtered)
        # The comparison is not vacuous: queries matched, and files were skipped.
        assert hits > 80
        assert len(skipped) > 300

    def test_random_documents_never_lose_a_match(self):
        """Seeded fuzz over the things the byte filter reasons about: word
        boundaries, whitespace encodings, punctuation, quotes, backslashes,
        text blocks, and both JSON escaping modes."""
        import random
        rng = random.Random(20261208)
        words = ["chat", "search", "index", "Chat", "SEARCH", "x", "ab", "n",
                 "u00e9", "foo.bar", 'say"hi"', "back\\slash", "caf\u00e9",
                 "\u212aelvin", "kelvin", "\u017ftall", "stall", "a_b", "42"]
        gaps = [" ", "  ", "\n", "\t", "\r\n", "\u00a0", "\u2028", "\x0b",
                "\x1c", " \n\t ", "-", ".", "/", '"', "\\", "\\n", ""]

        def text():
            return "".join(rng.choice(words) + rng.choice(gaps)
                           for _ in range(rng.randint(1, 8)))

        def content():
            if rng.random() < 0.4:
                return [({"type": "text", "text": text()} if rng.random() < 0.8
                         else {"type": "image", "note": text()})
                        for _ in range(rng.randint(1, 4))]
            return text()

        matched = skipped = 0
        for _ in range(4000):
            data = {"id": "c", "title": text(),
                    "messages": [{"role": "human", "content": content()}
                                 for _ in range(rng.randint(1, 3))]}
            raw = json.dumps(data, ensure_ascii=rng.random() < 0.5).encode("utf-8")
            query = " ".join(rng.choice(words) for _ in range(rng.randint(1, 3)))
            case_sensitive = rng.random() < 0.3
            hit = cs._search_one_chat(
                data, "p1", cs.compile_query(query, case_sensitive), 150)
            may = cs._raw_may_match(raw, cs.raw_filter(query))
            if hit is not None:
                matched += 1
                assert may, (query, case_sensitive, raw)
            elif not may:
                skipped += 1
        assert matched > 300
        assert skipped > 300

    def test_fold_markers_cover_every_ascii_equivalent(self):
        """Every non-ASCII character re.IGNORECASE matches against an ASCII
        letter, digit or underscore is one the filter refuses to skip on."""
        non_ascii = "".join(chr(c) for c in range(0x80, 0x110000)
                            if not 0xD800 <= c <= 0xDFFF)
        equivalents = set(re.findall(r"[a-z0-9_]", non_ascii, re.IGNORECASE))
        assert equivalents, "expected re.IGNORECASE to equate some characters"
        for ch in equivalents:
            letters = [c for c in "abcdefghijklmnopqrstuvwxyz0123456789_"
                       if re.fullmatch(c, ch, re.IGNORECASE)]
            assert letters, hex(ord(ch))
            escaped = json.dumps(ch).strip('"').lower().encode("ascii")
            for letter in letters:
                forms = cs._FOLD_MARKERS[letter]
                assert ch.encode("utf-8") in forms, hex(ord(ch))
                assert escaped in forms, hex(ord(ch))

    def test_markers_follow_the_letters_in_the_query(self):
        assert cs.raw_filter("renderer death")[2] == ()
        assert set(cs.raw_filter("Kelp")[2]) == set(cs._FOLD_MARKERS["k"])
        assert set(cs.raw_filter("is")[2]) == \
            set(cs._FOLD_MARKERS["i"]) | set(cs._FOLD_MARKERS["s"])
        # A query typed with the non-ASCII form folds to the letter.
        assert set(cs.raw_filter("\u017f")[2]) == set(cs._FOLD_MARKERS["s"])


class TestCancellation:
    def test_scan_stops_reading_when_told_to(self, home, monkeypatch):
        for i in range(20):
            _write(home, f"c{i:02d}", ["needle"])
        reads = []
        real = cs._read_chat_data
        monkeypatch.setattr(cs, "_read_chat_data",
                            lambda p, *a: reads.append(p.stem) or real(p, *a))
        with pytest.raises(cs.SearchCancelled):
            search_chats(home, "p1", "needle", should_stop=lambda: len(reads) >= 3)
        assert len(reads) == 3

    def test_scan_completes_when_not_told_to(self, home):
        for i in range(20):
            _write(home, f"c{i:02d}", ["needle"])
        calls = []
        r = search_chats(home, "p1", "needle",
                         should_stop=lambda: calls.append(1) and False)
        assert len(r) == 20
        assert len(calls) == 20


class TestEndpoint:
    @pytest.fixture
    def client(self, home):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        (home / "projects" / "p1" / "project.json").write_text(json.dumps({
            "id": "p1", "name": "T", "path": "/x",
            "settings": {"defaultContextIds": [], "defaultSkillIds": []},
            "createdAt": int(time.time() * 1000),
            "lastAccessedAt": int(time.time() * 1000),
        }))
        with patch.dict(os.environ, {"ZIYA_HOME": str(home)}):
            with patch("app.api.chats.get_ziya_home", return_value=home):
                with patch("app.api.chats.get_project_dir",
                           return_value=home / "projects" / "p1"):
                    from app.api.chats import router
                    app = FastAPI()
                    app.include_router(router)
                    yield TestClient(app)

    def test_default_response_is_bounded(self, client, home):
        for i in range(230):
            # Title without the letter, so totalMatches counts messages only.
            _write(home, f"c{i:03d}", ["e" * 5_000] * 30, title="X", last=1000 + i)
        res = client.get("/api/v1/projects/p1/chats/search", params={"q": "e"})
        assert res.status_code == 200
        body = res.json()
        assert len(body) == 200
        assert res.headers["X-Ziya-Search-Total"] == "230"
        assert all(len(r["matches"]) == 20 for r in body)
        assert all(r["totalMatches"] == 30 for r in body)
        # 230 chats x 30 messages x 5,000 occurrences, unbounded, is 34.5
        # million positions; bounded it is under 2 MB.
        assert len(res.content) < 2_000_000

    def test_limit_and_max_matches_reach_the_scan(self, client, home):
        for i in range(6):
            _write(home, f"c{i}", ["needle"] * 4, last=1000 + i)
        res = client.get("/api/v1/projects/p1/chats/search",
                         params={"q": "needle", "limit": 2, "max_matches": 1,
                                 "sort": "newest"})
        body = res.json()
        assert [r["conversationId"] for r in body] == ["c5", "c4"]
        assert [len(r["matches"]) for r in body] == [1, 1]
        assert res.headers["X-Ziya-Search-Total"] == "6"

    def test_newer_search_from_the_same_page_ends_the_older(self, client, home,
                                                            monkeypatch):
        """The endpoint hands the scan a should_stop tied to the page's
        newest search, and a cancelled scan is a 409, not a result."""
        import app.api.chats as chats_api
        seen = {}

        def fake(**kw):
            stop = kw["should_stop"]
            seen["before"] = stop()
            # What a second request with the same client id does on arrival.
            chats_api._latest_search["page-1"] = next(chats_api._search_seq)
            seen["after"] = stop()
            raise cs.SearchCancelled("x")

        monkeypatch.setattr(cs, "search_chats", fake)
        res = client.get("/api/v1/projects/p1/chats/search",
                         params={"q": "needle", "client": "page-1"})
        assert seen == {"before": False, "after": True}
        assert res.status_code == 409

    def test_two_pages_do_not_end_each_other(self, client, home, monkeypatch):
        import app.api.chats as chats_api
        seen = {}

        def fake(**kw):
            chats_api._latest_search["page-2"] = next(chats_api._search_seq)
            seen["stop"] = kw["should_stop"]()
            return []

        monkeypatch.setattr(cs, "search_chats", fake)
        res = client.get("/api/v1/projects/p1/chats/search",
                         params={"q": "needle", "client": "page-1"})
        assert res.status_code == 200
        assert seen == {"stop": False}

    def test_without_a_client_id_nothing_is_cancellable(self, client, home,
                                                        monkeypatch):
        seen = {}
        monkeypatch.setattr(cs, "search_chats",
                            lambda **kw: seen.update(stop=kw["should_stop"]) or [])
        res = client.get("/api/v1/projects/p1/chats/search", params={"q": "needle"})
        assert res.status_code == 200
        assert seen == {"stop": None}
