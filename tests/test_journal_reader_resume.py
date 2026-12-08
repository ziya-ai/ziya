"""JournalReader.read continues from where its last page ended.

A waiter (job_wait, shadow_wait) polls ``read(cursor)`` every 0.2 s for as
long as its command runs.  Each call parsed the journal from its first
line: 42 ms per poll on a 3.4 MB journal, and the stall dump of 2026-12-06
had 21 waiters doing it.  The reader now keeps the byte position of the
page it last returned.  What it returns must be what a reader starting
from the top returns, in every case below.
"""
import json
import os
import threading
import time

import pytest

from app.shadow import journal as jmod
from app.shadow.journal import JournalReader, compile_search_pattern, searchable_text
from app.utils.journal_wait import PollWaiter, parse_wait_request, wait_on_journal


def _line(seq, t="output", **kw):
    return json.dumps({"t": t, "seq": seq, "ts": "x", "cmd_seq": 1,
                       "text": f"line {seq} é\n", **kw}, ensure_ascii=False) + "\n"


def _write(path, seqs, mode="a"):
    with open(path, mode, encoding="utf-8") as f:
        for s in seqs:
            f.write(_line(s))


@pytest.fixture
def decoded(monkeypatch):
    """Counts the lines the reader parses."""
    calls = []
    real = jmod.decode_line
    monkeypatch.setattr(jmod, "decode_line", lambda line: (calls.append(1), real(line))[1])
    return calls


def _fresh(path, from_seq, n=500):
    return JournalReader(str(path)).read(from_seq, n)


def test_an_idle_poll_parses_nothing_and_a_new_record_parses_only_itself(tmp_path, decoded):
    path = tmp_path / "journal.jsonl"
    _write(path, range(1, 401))
    reader = JournalReader(str(path))
    page = reader.read(1, 500)
    assert [r["seq"] for r in page["records"]] == list(range(1, 401))
    assert len(decoded) == 400                       # control: the first read parses all

    del decoded[:]
    again = reader.read(page["next_seq"], 500)
    assert again == {"records": [], "next_seq": 401}
    assert decoded == []                             # was 400 per poll

    _write(path, [401, 402])
    more = reader.read(401, 500)
    assert [r["seq"] for r in more["records"]] == [401, 402] and more["next_seq"] == 403
    assert len(decoded) == 2
    assert more == _fresh(path, 401)


@pytest.mark.parametrize("page_size", [1, 7, 500])
def test_paging_returns_what_a_reader_from_the_top_returns(tmp_path, page_size):
    path = tmp_path / "journal.jsonl"
    _write(path, range(1, 61))
    with open(path, "a", encoding="utf-8") as f:
        f.write("\n")                                # a blank line mid-file
    _write(path, range(61, 91))
    reader, cursor, seen = JournalReader(str(path)), 1, []
    while True:
        page = reader.read(cursor, page_size)
        assert page == _fresh(path, cursor, page_size)
        if not page["records"]:
            break
        seen += [r["seq"] for r in page["records"]]
        cursor = page["next_seq"]
    assert seen == list(range(1, 91))
    # A caller that goes back is served from the top, not from the position.
    assert reader.read(5, 3) == _fresh(path, 5, 3)
    assert [r["seq"] for r in reader.read(5, 3)["records"]] == [5, 6, 7]


def test_a_line_still_being_written_is_returned_once_when_it_is_whole(tmp_path):
    path = tmp_path / "journal.jsonl"
    _write(path, [1, 2])
    reader = JournalReader(str(path))
    assert reader.read(1)["next_seq"] == 3
    whole = _line(3)
    with open(path, "a", encoding="utf-8") as f:
        f.write(whole[:20])                          # torn: no newline yet
    assert reader.read(3) == {"records": [], "next_seq": 3}
    with open(path, "a", encoding="utf-8") as f:
        f.write(whole[20:])
    page = reader.read(3)
    assert [r["seq"] for r in page["records"]] == [3]
    assert reader.read(page["next_seq"]) == {"records": [], "next_seq": 4}


def test_a_rotated_journal_is_read_from_its_start(tmp_path):
    path = tmp_path / "journal.jsonl"
    _write(path, range(1, 51))
    reader = JournalReader(str(path))
    assert reader.read(1)["next_seq"] == 51
    # ziya-jobwrap rotation: the file is moved aside and a new one begun.
    os.replace(path, tmp_path / "journal.1.jsonl")
    _write(path, [51, 52])
    page = reader.read(51)
    assert [r["seq"] for r in page["records"]] == [51, 52]
    # Shadow rotation: rewritten without its oldest records, then replaced.
    tmp = tmp_path / "journal.journal.tmp"
    _write(tmp, [52, 53, 54], mode="w")
    os.replace(tmp, path)
    page = reader.read(53)
    assert [r["seq"] for r in page["records"]] == [53, 54]
    assert page == _fresh(path, 53)


def test_a_missing_journal_reads_as_empty(tmp_path):
    reader = JournalReader(str(tmp_path / "nope.jsonl"))
    assert reader.read(1) == {"records": [], "next_seq": 1}


def test_a_wait_does_not_reparse_the_journal_on_every_poll(tmp_path, decoded):
    # The seam: wait_on_journal, as JobManager.wait calls it, with one reader.
    path = tmp_path / "journal.jsonl"
    with open(path, "w", encoding="utf-8") as f:
        f.write(json.dumps({"t": "cmd", "seq": 1, "ts": "x", "text": "make"}) + "\n")
    _write(path, range(2, 302))
    spec, err = parse_wait_request(
        {"until": ["exit"], "cmd_seq": 1, "pattern": None, "lines": 5, "quiet_ms": 800,
         "from_seq": 1, "timeout_ms": 10_000, "max_tail_records": 100},
        cap_ms=3_600_000, max_tail_records=500, compile_pattern=compile_search_pattern)
    assert err is None

    def finish():
        time.sleep(1.0)                              # five polls at 0.2 s
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": "exit", "seq": 302, "ts": "x", "cmd_seq": 1, "code": 0}) + "\n")

    t = threading.Thread(target=finish)
    t.start()
    result = wait_on_journal(JournalReader(str(path)), spec, waiter=PollWaiter(0.2),
                             searchable_text=searchable_text, stopped=lambda: None)
    t.join()
    assert result["reason"] == "exit" and result["exit_code"] == 0
    assert result["new_records"] == 302
    assert len(decoded) == 302                       # each line once; was 301 per poll
