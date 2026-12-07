"""Stall report of 2026-12-06 (jaque): the loop was in rem_phase ->
_is_mature -> MemoryStorage.get, which scanned the whole store per ref."""
import asyncio
import threading

import pytest

from app.memory import rem
from app.models.memory import Memory, MindMapNode
from app.storage.memory import MemoryStorage


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_EMBEDDING_PROVIDER", "none")
    import app.services.embedding_service as es
    monkeypatch.setattr(es, "_provider", None)
    monkeypatch.setattr(es, "_cache", None)
    return MemoryStorage(tmp_path / "mem")


class _Counting(list):
    """The raw cache, counting full passes over it."""
    passes = 0

    def __iter__(self):
        type(self).passes += 1
        return super().__iter__()


def test_get_looks_memories_up_without_scanning_the_store(storage, monkeypatch):
    for i in range(50):
        storage.save(Memory(id=f"m_{i}", content=f"fact {i}"))
    raw = _Counting(storage._load_memories())
    _Counting.passes = 0
    monkeypatch.setattr(storage, "_load_memories", lambda: raw)
    got = [storage.get(f"m_{i}") for i in range(50)]
    assert [m.content for m in got] == [f"fact {i}" for i in range(50)]   # control: found
    assert storage.get("m_missing") is None
    assert _Counting.passes == 1                           # was one scan per get
    assert storage.get("m_1") is not got[1]                # still a fresh object per call


def test_get_sees_writes_and_keeps_the_first_of_a_duplicate(storage):
    storage.save(Memory(id="m_a", content="one"))
    assert storage.get("m_a").content == "one"
    storage.save(Memory(id="m_a", content="two"))
    assert storage.get("m_a").content == "two"
    storage.save(Memory(id="m_b", content="new"))
    assert storage.get("m_b").content == "new"
    raw = storage._load_memories()
    raw.append({**raw[0], "content": "shadow"})            # a duplicate id, after the first
    storage._raw_index = None
    assert storage.get("m_a").content == "two"


def test_rem_maturity_checks_run_off_the_event_loop(monkeypatch):
    seen = []

    def mature(node, store):
        seen.append(threading.current_thread())
        return False, "probe"

    monkeypatch.setattr(rem, "_is_mature", mature)

    class Store:
        def list_mindmap_nodes(self):
            return [MindMapNode(id="n1", handle="h", memory_refs=["m"])]

    async def main():
        return await rem.rem_phase(Store()), threading.current_thread()

    summary, loop_thread = asyncio.run(main())
    assert summary["nodes_evaluated"] == 1 and summary["nodes_mature"] == 0   # control
    assert seen and seen[0] is not loop_thread


def _days_ago(n):
    import time
    return time.strftime("%Y-%m-%d", time.localtime(time.time() - n * 86400))


def test_rem_reads_the_recent_syntheses_once_per_pass(monkeypatch):
    syn = Memory(id="syn", content="principle", learned_from="rem_synthesis",
                 created=_days_ago(3), relations={"elaborates": ["a1", "a2"]})
    calls = []

    class Store:
        def list_mindmap_nodes(self):
            return [MindMapNode(id="na", handle="a", memory_refs=["a1", "a2"]),
                    MindMapNode(id="nb", handle="b", memory_refs=["b1", "b2"]),
                    MindMapNode(id="nc", handle="c", memory_refs=["c1", "c2"])]

        def list_memories(self, status="active"):
            calls.append(status)
            return [syn]

    async def none(*_a, **_k):
        return None

    async def no_contest(*_a, **_k):
        return []

    monkeypatch.setattr(rem, "_is_mature", lambda node, store: (True, ""))
    monkeypatch.setattr(rem, "synthesize_node", none)
    monkeypatch.setattr(rem, "detect_staleness", no_contest)
    summary = asyncio.run(rem.rem_phase(Store()))
    assert summary["nodes_mature"] == 3
    assert summary["syntheses_skipped_cooldown"] == 1          # control: "na" is covered
    assert len(calls) == 1, calls                               # was once per mature node


def test_a_mock_store_is_not_mistaken_for_a_real_one():
    from unittest.mock import MagicMock
    from app.storage.memory import read_only_memories
    store = MagicMock()
    store.list_memories.return_value = [Memory(content="x")]
    assert [m.content for m in read_only_memories(store)] == ["x"]


def test_should_synthesize_reads_the_store_when_not_given_the_list():
    syn = Memory(id="syn", content="p", learned_from="rem_synthesis",
                 created=_days_ago(3), relations={"elaborates": ["m1"]})
    store = type("S", (), {"list_memories": lambda self, status="active": [syn]})()
    assert rem._should_synthesize(MindMapNode(id="n", handle="h", memory_refs=["m1"]), store) is False
