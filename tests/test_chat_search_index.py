"""In-memory candidate filter for chat search (app/utils/chat_search_index.py).

Before: every search opened, decrypted and parsed every chat file in scope
(~9 s for all projects on a 2,350-chat install).  Overlapping searches, one
per debounced keystroke, went past the browser's 25 s deadline and the
client fell back to a partial IndexedDB scan: "searches miss terms".

The filter only decides which files the unchanged matcher reads, so the
property that matters is equivalence: results with the index equal results
of a full scan, for every query shape the matcher accepts.
"""
import json
import os
import random
import threading
import time

import pytest

from app.storage import chat_search as chat_search_mod
from app.storage.chat_search import compile_query, search_chats
from app.utils import chat_search_index as csi
from tests.test_chat_history_tools import NOW_MS, _msg, env  # noqa: F401

TRICKY = {
    "c_mono": "the counter is nonmonotonic per key_id bin",
    "c_stall": "log line: ⏱️  STALL detected after 30s",
    "c_longs": "an old ſtall spelled with a long s",
    "c_kelvin": "temperature in \u212aelvin units",
    "c_turk": "flew to \u0130stanbul then home",
    "c_wrap": "phrase split foo\n\nbar across lines",
    "c_punct": "loss was 2.1% via file_read: app/x.py",
    "c_hex": "commit E352B804 fixed it",
    "c_short": "ab cd",
}


@pytest.fixture
def corpus(env):
    chats = env["ziya_home"] / "projects" / env["pid_b"] / "chats"
    for i, (cid, body) in enumerate(TRICKY.items()):
        rec = {"id": cid, "title": f"T {cid}", "messages": [
            _msg("human", "question", NOW_MS - 10 + i),
            _msg("assistant", [{"type": "text", "text": body}], NOW_MS - 5 + i),
        ], "createdAt": NOW_MS - 100, "lastActiveAt": NOW_MS - 50 + i,
            "_version": NOW_MS}
        (chats / f"{cid}.json").write_text(json.dumps(rec))
    csi.get_index().clear()
    yield env
    csi.get_index().clear()


def _search(env, q, monkeypatch, indexed, **kw):
    monkeypatch.setenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", "" if indexed else "1")
    return [(r["conversationId"], r["totalMatches"]) for r in
            search_chats(env["ziya_home"], env["pid_a"], q, all_projects=True, **kw)]


QUERIES = ["monotonic", "MONOTONIC", "stall", "⏱️ STALL", "kelvin", "istanbul",
           "foo bar", "file_read:", "2.1%", "ab", "e352b804", "widget_parser",
           "zzzqqq never present", "per key_id"]


@pytest.mark.parametrize("q", QUERIES)
@pytest.mark.parametrize("case_sensitive", [False, True])
def test_indexed_results_equal_full_scan(corpus, monkeypatch, q, case_sensitive):
    full = _search(corpus, q, monkeypatch, indexed=False, case_sensitive=case_sensitive)
    fast = _search(corpus, q, monkeypatch, indexed=True, case_sensitive=case_sensitive)
    assert fast == full


def test_equivalence_set_is_not_vacuous(corpus, monkeypatch):
    # Positive control: the fold cases really do match under the old scan.
    for q, cid in [("stall", "c_longs"), ("kelvin", "c_kelvin"),
                   ("istanbul", "c_turk"), ("monotonic", "c_mono"),
                   ("foo bar", "c_wrap"), ("e352b804", "c_hex")]:
        assert cid in {c for c, _ in _search(corpus, q, monkeypatch, indexed=False)}, q


def test_filter_never_drops_a_true_match_randomised():
    rnd = random.Random(1234)
    alphabet = "abcXYZ019_ -.:/\n\tſ\u212a\u0130\u0131é⏱️"
    for _ in range(600):
        doc = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(5, 80)))
        i = rnd.randrange(len(doc))
        q = doc[i:i + rnd.randint(1, 20)]
        if not q.strip() or not compile_query(q).search(doc):
            continue
        bm = csi.text_bitmap(doc)
        for c in csi.query_codes(q):
            assert bm[c >> 3] & (1 << (c & 7)), (doc, q)


def test_second_search_reads_only_candidates(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    search_chats(corpus["ziya_home"], corpus["pid_a"], "warmup", all_projects=True)
    reads = []
    real = chat_search_mod._read_chat_data
    monkeypatch.setattr(chat_search_mod, "_read_chat_data",
                        lambda p, *a: reads.append(p.stem) or real(p, *a))
    hits = search_chats(corpus["ziya_home"], corpus["pid_a"], "monotonic",
                        all_projects=True)
    assert [h["conversationId"] for h in hits] == ["c_mono"]
    assert reads == ["c_mono"]


def test_query_without_trigrams_falls_back_to_full_scan(corpus, monkeypatch):
    assert csi.query_codes("2.1%") == [] and csi.query_codes("ab") == []
    assert csi.candidate_files(corpus["ziya_home"], corpus["pid_a"], True, "ab") is None
    # ...and the full scan still finds it.
    assert ("c_short", 1) in _search(corpus, "ab", monkeypatch, indexed=True)


def test_changed_new_deleted_and_inactive_chats(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    home, pa = corpus["ziya_home"], corpus["pid_a"]
    chats = home / "projects" / corpus["pid_b"] / "chats"
    ids = lambda q: {h["conversationId"] for h in search_chats(home, pa, q, all_projects=True)}
    assert ids("quokka") == set()

    rec = json.loads((chats / "c_mono.json").read_text())
    rec["messages"].append(_msg("assistant", "a quokka appeared", NOW_MS))
    (chats / "c_mono.json").write_text(json.dumps(rec))
    new = {**rec, "id": "c_new", "messages": [_msg("human", "another quokka", NOW_MS)]}
    (chats / "c_new.json").write_text(json.dumps(new))
    assert ids("quokka") == {"c_mono", "c_new"}

    (chats / "c_new.json").unlink()
    rec["isActive"] = False
    (chats / "c_mono.json").write_text(json.dumps(rec))
    assert ids("quokka") == set()
    assert not any(k.endswith("c_new.json") for k in csi.get_index()._entries)


def test_encrypted_chat_is_indexed(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    hits = search_chats(corpus["ziya_home"], corpus["pid_a"], "imported",
                        all_projects=True)
    assert [h["conversationId"] for h in hits] == [corpus["beta"]]


def test_project_scope_is_respected(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    assert search_chats(corpus["ziya_home"], corpus["pid_a"], "monotonic") == []
    hits = search_chats(corpus["ziya_home"], corpus["pid_b"], "monotonic")
    assert [h["conversationId"] for h in hits] == ["c_mono"]


def test_concurrent_cold_searches_build_once(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    built = []
    real = csi.text_signature
    monkeypatch.setattr(csi, "text_signature", lambda t: built.append(1) or real(t))
    threads = [threading.Thread(target=search_chats, args=(
        corpus["ziya_home"], corpus["pid_a"], "monotonic"), kwargs={"all_projects": True})
        for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    n_files = sum(1 for p in (corpus["ziya_home"] / "projects").glob("*/chats/*.json")
                  if not p.name.startswith("_"))
    assert len(built) == n_files


def test_memory_is_one_bitmap_per_chat(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    search_chats(corpus["ziya_home"], corpus["pid_a"], "warmup", all_projects=True)
    idx = csi.get_index()
    assert len(idx) > 0
    assert all(len(e.bitmap) == csi.BITMAP_BYTES == 6332 for e in idx._entries.values())


def test_unreadable_file_is_cached_then_retried(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    home, pa = corpus["ziya_home"], corpus["pid_a"]
    bad = home / "projects" / corpus["pid_b"] / "chats" / "c_bad.json"
    good = json.dumps({"id": "c_bad", "title": "t",
                       "messages": [_msg("human", "a quokka", NOW_MS)]})
    # Same size as the readable version, so restoring it with the same
    # mtime leaves the stamp unchanged: only the retry window can find it.
    bad.write_bytes(b"\x95" * len(good.encode()))
    reads = []
    real = chat_search_mod._read_chat_data
    monkeypatch.setattr(chat_search_mod, "_read_chat_data",
                        lambda p, *a: reads.append(p.stem) or real(p, *a))
    search_chats(home, pa, "quokka", all_projects=True)
    assert reads.count("c_bad") == 1
    reads.clear()
    search_chats(home, pa, "quokka", all_projects=True)
    assert "c_bad" not in reads            # cached failure, not re-read
    st = bad.stat()
    bad.write_text(good)
    os.utime(bad, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert bad.stat().st_size == st.st_size
    # Within the window the cached failure still hides it...
    assert search_chats(home, pa, "quokka", all_projects=True) == []
    # ...past it, the file is read again and found.
    csi.get_index()._entries[str(bad)].failed_at -= csi.UNREADABLE_RETRY_S + 1
    hits = search_chats(home, pa, "quokka", all_projects=True)
    assert [h["conversationId"] for h in hits] == ["c_bad"]


def test_kill_switch(corpus, monkeypatch):
    monkeypatch.setenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", "1")
    assert csi.candidate_files(corpus["ziya_home"], corpus["pid_a"], True, "monotonic") is None


def test_fold_fast_path_equals_translate_for_every_input_shape():
    """_fold skips str.translate unless one of the four mapped characters is
    present (the translate was 60% of a cold index build, 2026-11-12).  The
    result must be what the unconditional translate produced."""
    from app.utils import chat_search_index as ci
    samples = ["Plain ASCII Text_9", "emoji \U0001f50d and \u00e9 only",
               "\u212aelvin", "long \u017f", "dotted \u0130 dotless \u0131",
               "mixed \u212a\u017f\u0130\u0131 ABC \U0001f50d", ""]
    for s in samples:
        assert ci._fold(s) == s.translate(ci._FOLD).lower(), s
    # The mapped characters really are folded to ASCII (not just equal to
    # the reference by both being wrong).
    assert ci._fold("\u212aELVIN \u017f\u0130\u0131") == "kelvin sii"
    assert set(ci._FOLD_CHARS) == {chr(k) for k in ci._FOLD}


# ---------------------------------------------------------------------------
# 5-gram Bloom filter (2026-12-11).  Trigrams stop discriminating in a large
# chat: on a 472 MB project "renderer death" passed 93% of the bytes and a
# string found nowhere still had ~100 MB parsed.  The Bloom filter is a
# second filter in front of the same matcher, so the property is unchanged:
# it must never drop a chat the matcher would hit.
# ---------------------------------------------------------------------------

needs_numpy = pytest.mark.skipif(csi._np is None, reason="numpy not installed")

UNICODE_SAMPLES = [
    "", "ab", "Plain ASCII Text_9 over  two   lines\n\tand a TAB",
    "emoji \U0001f50d and \u00e9 only", "\u212aelvin \u017ftall \u0130stanbul d\u0131sk",
    "MiXeD_Case123 file_read: app/x.py 2.1% E352B804",
    "nbsp\u00a0between\u2003words\u3000and\u2028lines", "\x1c\x1dsep\x1e\x1fsep",
    "lone surrogate \ud83d here", "ÅNGSTRÖM Ω ǅ ẞ straße ΣΊΣΥΦΟΣ",
]


def test_whitespace_and_fold_tables_are_complete():
    """The filter is only safe if it treats as whitespace everything the
    pattern's \\s accepts, and folds every character outside ASCII that
    lower-cases into the alphabet (the byte table folds A-Z only)."""
    assert csi.ASCII_WS == "".join(chr(i) for i in range(128) if chr(i).isspace())
    assert csi.NON_ASCII_WS == "".join(
        chr(i) for i in range(128, 0x110000) if chr(i).isspace())
    import re
    ws = re.compile(r"\s")
    assert all(ws.fullmatch(c) for c in csi.ASCII_WS + csi.NON_ASCII_WS)
    alnum = re.compile("[a-z0-9_]")
    lowers_into_alphabet = {chr(i) for i in range(128, 0x110000)
                            if alnum.search(chr(i).lower())}
    assert lowers_into_alphabet <= set(csi._FOLD_CHARS)


@needs_numpy
def test_numpy_bitmap_equals_the_python_one():
    rnd = random.Random(99)
    alphabet = "abcXYZ019_ -.:/\n\tſ\u212a\u0130\u0131é⏱️\u00a0\u2003"
    docs = UNICODE_SAMPLES + ["".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 200)))
                              for _ in range(300)]
    for doc in docs:
        assert csi.text_signature(doc)[0] == csi._py_bitmap(doc), doc
    assert any(b for b in csi._py_bitmap(UNICODE_SAMPLES[2]))     # not all-zero


@needs_numpy
def test_bloom_never_drops_a_true_match_randomised():
    rnd = random.Random(4321)
    words = ["Renderer", "death", "ab", "c", "STALL", "ſtall", "\u212aelvin",
             "\u0130stanbul", "file_read:", "x9_y", "é", "2.1%", "⏱️"]
    gaps = [" ", "  ", "\n", "\n\n", "\t", "\u00a0", "\u2003 ", "\x1f", "\u3000\n"]
    checked = with_grams = 0
    for _ in range(1500):
        doc = "".join(rnd.choice(words) + rnd.choice(gaps) for _ in range(rnd.randint(2, 12)))
        toks = doc.split()
        i = rnd.randrange(len(toks))
        q = rnd.choice([" ", "  ", "\t"]).join(toks[i:i + rnd.randint(1, 4)])
        q = rnd.choice([q, q.lower(), q.upper(), q[1:], q[:-1]])
        for cs_flag in (False, True):
            if not q.strip() or not compile_query(q, cs_flag).search(doc):
                continue
            checked += 1
            grams = csi.gram_codes(q)
            with_grams += bool(grams)
            assert csi.bloom_may_contain(csi.text_signature(doc)[1], grams), (doc, q)
    assert checked > 1000 and with_grams > 500      # the property was exercised


@needs_numpy
def test_bloom_rejects_what_trigrams_pass():
    """Positive control for the test above: the filter is not all-ones."""
    doc = "death came for the renderer"
    q = "renderer death"
    bitmap, bloom = csi.text_signature(doc)
    assert all(bitmap[c >> 3] & (1 << (c & 7)) for c in csi.query_codes(q))
    assert not csi.bloom_may_contain(bloom, csi.gram_codes(q))
    assert csi.bloom_may_contain(csi.text_signature("the Renderer\n\n DEATH")[1],
                                 csi.gram_codes(q))


@needs_numpy
def test_grams_across_a_chunk_boundary_are_kept(monkeypatch):
    text = "alpha beta_gamma  DELTA\nepsilon zeta eta theta iota kappa" * 3
    whole = csi.text_signature(text)
    for chunk in (1, 2, 3, 7, 16):
        monkeypatch.setattr(csi, "_CHUNK", chunk)
        assert csi.text_signature(text) == whole, chunk


@needs_numpy
def test_bloom_size_follows_the_text(monkeypatch):
    assert len(csi.text_signature("tiny")[1]) == (1 << csi.BLOOM_MIN_LOG2) // 8
    big = csi.text_signature("word%d " % 7 * 40000)[1]
    assert len(big) > (1 << csi.BLOOM_MIN_LOG2) // 8
    assert len(big) & (len(big) - 1) == 0
    monkeypatch.setattr(csi, "BLOOM_MAX_LOG2", 11)
    assert len(csi.text_signature("word%d " % 7 * 40000)[1]) == (1 << 11) // 8


def _decoy_corpus(corpus):
    """c_decoy holds every trigram of 'renderer death' but not the phrase;
    c_phrase holds the phrase, wrapped over a line break."""
    chats = corpus["ziya_home"] / "projects" / corpus["pid_b"] / "chats"
    for cid, body in (("c_decoy", "death came for the renderer"),
                      ("c_phrase", "then the Renderer\n\nDeath was logged")):
        (chats / f"{cid}.json").write_text(json.dumps({
            "id": cid, "title": f"T {cid}", "lastActiveAt": NOW_MS,
            "messages": [_msg("assistant", body, NOW_MS)]}))
    csi.get_index().clear()


def _reads_for(corpus, monkeypatch, q):
    search_chats(corpus["ziya_home"], corpus["pid_a"], "warmup", all_projects=True)
    reads = []
    real = chat_search_mod._read_chat_data
    monkeypatch.setattr(chat_search_mod, "_read_chat_data",
                        lambda p, *a: reads.append(p.stem) or real(p, *a))
    hits = search_chats(corpus["ziya_home"], corpus["pid_a"], q, all_projects=True)
    return reads, [h["conversationId"] for h in hits]


@needs_numpy
def test_search_does_not_read_a_chat_the_bloom_rules_out(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    _decoy_corpus(corpus)
    reads, hits = _reads_for(corpus, monkeypatch, "renderer death")
    assert hits == ["c_phrase"]
    assert reads == ["c_phrase"]
    # The decoy is a chat the trigram bitmap alone lets through.
    e = csi.get_index()._entries[str(
        corpus["ziya_home"] / "projects" / corpus["pid_b"] / "chats" / "c_decoy.json")]
    assert all(e.bitmap[c >> 3] & (1 << (c & 7)) for c in csi.query_codes("renderer death"))


@needs_numpy
def test_phrase_of_short_words_is_filtered(corpus, monkeypatch):
    """'ab cd' has no trigram, so it used to read every chat in scope."""
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    assert csi.query_codes("ab cd") == [] and csi.gram_codes("AB  cd")
    reads, hits = _reads_for(corpus, monkeypatch, "ab cd")
    assert hits == ["c_short"] and reads == ["c_short"]


def test_without_numpy_the_trigram_filter_still_works(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    monkeypatch.setattr(csi, "_np", None)
    _decoy_corpus(corpus)
    reads, hits = _reads_for(corpus, monkeypatch, "renderer death")
    assert hits == ["c_phrase"]
    assert sorted(reads) == ["c_decoy", "c_phrase"]       # trigrams pass both
    assert all(e.bloom is None for e in csi.get_index()._entries.values())
    # A query with grams but no trigram scans what is in scope.
    assert "c_short" in {c for c, _ in _search(corpus, "ab cd", monkeypatch, indexed=True)}


@needs_numpy
def test_memory_counts_the_bloom_filters(corpus, monkeypatch):
    monkeypatch.delenv("ZIYA_DISABLE_CHAT_SEARCH_INDEX", raising=False)
    search_chats(corpus["ziya_home"], corpus["pid_a"], "warmup", all_projects=True)
    idx = csi.get_index()
    entries = [e for e in idx._entries.values() if e.bitmap]
    assert entries and all(e.bloom for e in entries)
    assert idx.memory_bytes() == sum(csi.BITMAP_BYTES + len(e.bloom) for e in entries)
