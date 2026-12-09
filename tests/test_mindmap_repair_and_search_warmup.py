"""Eleventh stall report of 2026-12-06: the loop waited for the GIL behind
repair_mindmap (a full rewrite of the memory store per placed memory) and
two searches building the chat search index from cold."""
import json
import sys
from pathlib import Path

import pytest

from app.models.memory import Memory, MindMapNode
from app.storage.memory import MemoryStorage
from app.utils import background_pace as bp


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_EMBEDDING_PROVIDER", "none")
    import app.services.embedding_service as es
    monkeypatch.setattr(es, "_provider", None)
    monkeypatch.setattr(es, "_cache", None)
    return MemoryStorage(tmp_path / "mem")


def test_repair_places_orphans_with_one_store_write(storage, monkeypatch):
    storage.save_mindmap_node(MindMapNode(id="n1", handle="alpha things", tags=["alpha"]))
    storage.save(Memory(id="m_seed", content="seed", tags=["alpha"]))
    storage.save_mindmap_node(MindMapNode(id="n1", handle="alpha things", tags=["alpha"],
                                          memory_refs=["m_seed"]))
    for i in range(10):
        storage.save(Memory(id=f"m_{i}", content=f"fact {i}", tags=["alpha"]))
    writes, real = [], storage._save_memories
    monkeypatch.setattr(storage, "_save_memories", lambda m: (writes.append(1), real(m))[1])

    result = storage.repair_mindmap()
    assert result["placed"] == 10                          # control: the orphans were placed
    node = storage.get_mindmap_node("n1")
    assert {f"m_{i}" for i in range(10)} <= set(node.memory_refs)
    assert all(storage.get(f"m_{i}").scope.domain_node == "n1" for i in range(10))
    assert len(writes) <= 2, len(writes)                   # was one per orphan


def test_place_memory_in_mindmap_still_places_and_saves(storage):
    storage.save_mindmap_node(MindMapNode(id="n1", handle="h", tags=["beta"]))
    m = Memory(id="m_x", content="x", tags=["beta"])
    storage.save(m)
    assert storage.place_memory_in_mindmap(m) == "n1"
    assert storage.get("m_x").scope.domain_node == "n1"
    assert "m_x" in storage.get_mindmap_node("n1").memory_refs


def test_repair_of_a_clean_store_writes_nothing(storage, monkeypatch):
    storage.save(Memory(id="m_a", content="a", tags=["alpha"]))
    storage.save_mindmap_node(MindMapNode(id="n1", handle="alpha", tags=["alpha"],
                                          memory_refs=["m_a"]))
    storage.repair_mindmap()                               # settle anything first
    writes, real = [], storage._write_json
    monkeypatch.setattr(storage, "_write_json",
                        lambda p, d: (writes.append(Path(p).name), real(p, d))[1])
    result = storage.repair_mindmap()
    assert result["dangling_refs_removed"] == 0 and result["roots_merged"] == 0
    assert writes == []                                    # was mindmap.json twice
    assert storage.get_mindmap_node("n1").memory_refs == ["m_a"]   # control: intact


def _home(tmp_path):
    home = tmp_path / ".ziya"
    for pid in ("p1", "p2"):
        chats = home / "projects" / pid / "chats"
        chats.mkdir(parents=True)
        (chats / f"c-{pid}.json").write_text(json.dumps({
            "id": f"c-{pid}", "title": "t", "projectId": pid, "createdAt": 1,
            "lastActiveAt": 1, "messages": [{"role": "human", "content": "zebrafish notes"}]}))
    return home


@pytest.fixture
def index():
    from app.utils import chat_search_index as csi
    csi.get_index().clear()
    yield csi.get_index()
    csi.get_index().clear()


def test_the_warm_up_builds_the_search_index_so_a_search_reads_nothing(tmp_path, index, monkeypatch):
    from app.storage import chat_search
    from app.utils import startup_warmup as sw
    home = _home(tmp_path)
    assert sw.warm_search_index(home) == 2
    monkeypatch.setattr(chat_search, "_read_chat_data",
                        lambda p, *a: pytest.fail(f"read {p} again"))
    got = index.candidates(home, "p1", True, "zebrafish")
    assert sorted(pid for pid, _ in got) == ["p1", "p2"]
    assert index.candidates(home, "p1", True, "walrus") == []   # control: the filter filters


def test_the_index_build_is_paced_on_the_warm_up_thread_only(tmp_path, index, monkeypatch):
    seen = []
    monkeypatch.setattr(bp, "MIN_PARSE_S", 0.0)
    monkeypatch.setattr(bp, "_sleep", lambda s: seen.append(
        Path(sys._getframe(2).f_code.co_filename).name))
    home = _home(tmp_path)
    index.warm(home / "projects", "p1")                         # a request: not paced
    assert seen == []
    index.clear()
    with bp.paced():
        index.warm(home / "projects", "p1")
    assert {"chat_search_index.py", "chat_search.py"} <= set(seen), seen
