"""Post-conversation extraction loads existing memories off the event loop
(sixth stall report of 2026-12-06: the loop was in
run_post_conversation_extraction validating and dumping 6,965 memories).
"""
import inspect

from app.memory import extractor


def test_the_helper_returns_every_active_memory_as_a_dict(monkeypatch):
    import app.storage.memory as mem
    from app.models.memory import Memory

    class Store:
        def list_memories(self, status="active"):
            assert status == "active"
            return [Memory(content="a"), Memory(content="b", layer="lexicon")]

    monkeypatch.setattr(mem, "get_memory_storage", lambda: Store())
    out = extractor._load_existing_memories()
    assert [m["content"] for m in out] == ["a", "b"]
    assert out[1]["layer"] == "lexicon" and isinstance(out[0], dict)


def test_extraction_loads_existing_memories_in_a_worker_thread():
    src = inspect.getsource(extractor.run_post_conversation_extraction)
    hop = src.index("await asyncio.to_thread(_load_existing_memories)")
    # Before the per-window extraction that uses them.
    assert hop < src.index("_split_into_topic_windows(messages)")
    assert "list_memories(" not in src                  # nothing loads them inline
