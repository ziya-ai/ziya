"""Post-save maintenance writes the memory store once per step, not once
per memory it touches (same pattern as repair_mindmap; 2026-12-06)."""
import numpy as np
import pytest

from app.memory import maintenance
from app.models.memory import Memory, MindMapNode
from app.storage.memory import MemoryStorage


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_EMBEDDING_PROVIDER", "none")
    import app.services.embedding_service as es
    monkeypatch.setattr(es, "_provider", None)
    monkeypatch.setattr(es, "_cache", None)
    return MemoryStorage(tmp_path / "mem")


def _count_writes(storage, monkeypatch):
    writes, real = [], storage._save_memories
    monkeypatch.setattr(storage, "_save_memories", lambda m: (writes.append(1), real(m))[1])
    return writes


def test_cell_division_moves_its_memories_in_one_write(storage, monkeypatch):
    ids = []
    for i in range(14):
        tags = ["alpha", "beta"] if i < 6 else ["alpha"]
        storage.save(Memory(id=f"m_{i}", content=f"fact {i}", tags=tags))
        ids.append(f"m_{i}")
    storage.save_mindmap_node(MindMapNode(id="n1", handle="alpha", tags=["alpha"],
                                          memory_refs=ids))
    writes = _count_writes(storage, monkeypatch)

    assert maintenance.maybe_divide_node(storage, "n1") == ["n1-beta"]   # control: it divided
    assert all(storage.get(f"m_{i}").scope.domain_node == "n1-beta" for i in range(6))
    assert storage.get("m_7").scope.domain_node != "n1-beta"
    assert len(writes) == 1, len(writes)                                  # was one per memory


class _Provider:
    def embed_text(self, text):
        return np.ones(4, dtype=np.float32)


class _Cache:
    def get(self, mid):
        return np.ones(4, dtype=np.float32)

    def search(self, vec, top_k=5, exclude_ids=None):
        return [("m_a", 0.95), ("m_b", 0.9), ("m_c", 0.85)]


def test_tag_enrichment_tags_its_neighbours_in_one_write(storage, monkeypatch):
    import app.services.embedding_service as es
    for mid in ("m_a", "m_b", "m_c"):
        storage.save(Memory(id=mid, content=mid, tags=["old"]))
    new = Memory(id="m_new", content="new", tags=["x", "y"])
    storage.save(new)
    monkeypatch.setattr(es, "get_embedding_provider", lambda: _Provider())
    monkeypatch.setattr(es, "get_embedding_cache", lambda: _Cache())
    writes = _count_writes(storage, monkeypatch)

    assert sorted(maintenance._enrich_related_tags(storage, new)) == ["m_a", "m_b", "m_c"]
    for mid in ("m_a", "m_b", "m_c"):
        assert set(storage.get(mid).tags) == {"old", "x", "y"}
    assert len(writes) == 1, len(writes)                                  # was one per neighbour
