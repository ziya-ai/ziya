"""ProposalsStore does not re-read its own log after its own writes.

Stall log of 2026-12-25: in 7 of its garbage-collection reports the
collecting thread was in ProposalsStore._read_lines / _projection.  The log
is one encrypted envelope (1,421 events, 2.5 MB on the reporting host), and
every append read, decrypted and parsed all of it twice: once inside the
write, and again on the next read because the write threw the cached
projection away.  Each parse builds tens of thousands of dicts that survive
long enough to reach the oldest generation, which is what brings on a full
collection.

What must hold:
  * after its own writes the store reads the file zero times;
  * the projection it keeps equals one built from the file;
  * a write by another instance (another process) is still seen, and an
    append after it keeps it (no lost update).
"""
from pathlib import Path

import pytest

from app.models.memory import MemoryProposal
from app.storage.proposals import ProposalsStore


@pytest.fixture
def reads(monkeypatch):
    """Paths of probationary.jsonl reads, in order."""
    seen = []
    real = Path.read_bytes

    def read_bytes(self):
        if self.name == "probationary.jsonl":
            seen.append(str(self))
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    return seen


def _p(text, conv="conv-a"):
    return MemoryProposal(content=text, conversation_id=conv)


def test_own_writes_are_not_read_back(tmp_path, reads):
    st = ProposalsStore(memory_dir=tmp_path)
    first = st.add(_p("fact one about the relay"), activity_count=1)
    reads.clear()
    st.add(_p("fact two about the relay"), activity_count=1)
    st.add(_p("fact one about the relay", conv="conv-b"), activity_count=1)   # corroboration
    st.record_signal(first, "used", 1)
    second = st.add(_p("fact three about the relay"), activity_count=1)
    st.mark_archived(second, reason="redundant")
    assert len(st.list_open()) == 2 and st.get(first)["corroborations"] == 1
    assert reads == [], f"read its own log back {len(reads)} times"


def test_kept_projection_equals_one_built_from_the_file(tmp_path):
    st = ProposalsStore(memory_dir=tmp_path)
    a = st.add(_p("alpha fact"), activity_count=1)
    b = st.add(_p("beta fact"), activity_count=1)
    st.add(_p("alpha fact", conv="conv-b"), activity_count=1)
    st.add(_p("alpha fact", conv="conv-b"), activity_count=1)      # not counted twice
    st.add(_p("alpha fact", conv="conv-c"), activity_count=1)
    st.record_signal(a, "used", 0.5)
    st.mark_promoted(b, "m_123")
    fresh = ProposalsStore(memory_dir=tmp_path)
    assert st.list_all() == fresh.list_all()                       # positive: the file holds all of it
    assert st.get(a)["corroborations"] == 2 and st.get(b)["target_memory_id"] == "m_123"


def test_another_writer_is_seen_and_not_lost(tmp_path, reads):
    st = ProposalsStore(memory_dir=tmp_path)
    other = ProposalsStore(memory_dir=tmp_path)          # what another process does
    st.add(_p("mine one"), activity_count=1)
    other.add(_p("theirs one"), activity_count=1)
    reads.clear()
    assert {r["content"] for r in st.list_open()} == {"mine one", "theirs one"}
    assert len(reads) == 1                                # the change it did not make is read
    st.add(_p("mine two"), activity_count=1)
    other.add(_p("theirs two"), activity_count=1)        # other's view is stale: it must read first
    fresh = ProposalsStore(memory_dir=tmp_path)
    assert {r["content"] for r in fresh.list_open()} == {
        "mine one", "theirs one", "mine two", "theirs two"}
    events = fresh._read_lines()
    assert len(events) == 4 and len({e["id"] for e in events}) == 4


def test_a_refused_write_changes_nothing(tmp_path, monkeypatch):
    st = ProposalsStore(memory_dir=tmp_path)
    st.add(_p("kept fact"), activity_count=1)
    monkeypatch.setenv("ZIYA_MEMORY_READONLY", "1")
    from app.utils import paths
    if paths.memory_writes_allowed():
        pytest.skip("read-only switch has another name here")
    st.add(_p("refused fact"), activity_count=1)
    assert [r["content"] for r in st.list_open()] == ["kept fact"]
