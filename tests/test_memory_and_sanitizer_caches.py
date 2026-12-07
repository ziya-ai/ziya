"""Two caches for work the stall reports of 2026-12-06 kept finding repeated:
cleaning the same history on every model call, and validating every memory
on every turn and check."""
import inspect

import pytest

from app.models.memory import Memory
from app.utils import garbled_text_detector as gtd
from app.utils import sanitizer_util as su

LONG = "The quick brown fox jumps over the lazy dog, again and again. " * 40


@pytest.fixture
def detector_calls(monkeypatch):
    su._CLEAN_CACHE.clear()
    calls, real = [], gtd.normalize_paste_artifacts
    monkeypatch.setattr(gtd, "normalize_paste_artifacts",
                        lambda t: (calls.append(len(t)), real(t))[1])
    yield calls
    su._CLEAN_CACHE.clear()


def test_the_same_message_is_cleaned_once(detector_calls):
    assert su.sanitize_message_content(LONG) == LONG
    assert len(detector_calls) == 1                     # control: it was scanned
    assert su.sanitize_message_content(LONG, "another turn") == LONG
    assert len(detector_calls) == 1
    blocks = su.sanitize_message_content([{"type": "text", "text": LONG}])
    assert blocks == [{"type": "text", "text": LONG}] and len(detector_calls) == 1
    assert su.sanitize_message_content(LONG + "!") == LONG + "!"
    assert len(detector_calls) == 2                     # a different text is scanned


def test_a_cleaned_message_comes_back_cleaned_from_the_cache(detector_calls):
    dirty = LONG + "\ue12c bullet"                       # a private-use glyph
    first = su.sanitize_message_content(dirty)
    assert "\ue12c" not in first and first != dirty
    assert su.sanitize_message_content(dirty) == first
    assert len(detector_calls) == 1


def test_short_messages_are_not_cached(detector_calls):
    su.sanitize_message_content("short")
    su.sanitize_message_content("short")
    assert len(detector_calls) == 2 and not su._CLEAN_CACHE


@pytest.fixture
def storage(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_EMBEDDING_PROVIDER", "none")
    import app.services.embedding_service as es
    monkeypatch.setattr(es, "_provider", None)
    from app.storage.memory import MemoryStorage
    return MemoryStorage(tmp_path / "mem")


def test_shared_memories_are_validated_once_per_load(storage, monkeypatch):
    import app.storage.memory as sm
    storage.save(Memory(id="m_a", content="alpha"))
    storage.save(Memory(id="m_b", content="beta", status="archived"))
    built, real = [], sm.SharedMemory
    monkeypatch.setattr(sm, "SharedMemory", lambda **kw: (built.append(kw["id"]), real(**kw))[1])

    first = storage.list_memories_shared()
    assert [m.id for m in first] == ["m_a"]
    assert [m.id for m in storage.list_memories_shared(status="archived")] == ["m_b"]
    assert [m.id for m in storage.list_memories_shared(status=None)] == ["m_a", "m_b"]
    assert sorted(built) == ["m_a", "m_b"]               # one validation each, for all three
    assert storage.list_memories_shared()[0] is first[0]
    # The ordinary listing still builds its own objects.
    assert storage.list_memories()[0] is not first[0]

    monkeypatch.setattr(sm, "SharedMemory", real)
    storage.save(Memory(id="m_c", content="gamma"))      # a write is seen
    assert [m.id for m in storage.list_memories_shared()] == ["m_a", "m_c"]


def test_a_shared_memory_refuses_a_field_change(storage):
    storage.save(Memory(id="m_a", content="alpha", tags=["t"]))
    shared = storage.list_memories_shared()[0]
    assert isinstance(shared, Memory) and shared.model_dump()["content"] == "alpha"
    with pytest.raises(Exception):
        shared.status = "archived"
    assert storage.list_memories_shared()[0].status == "active"
    edited = storage.list_memories()[0]                   # control: the editing path edits
    edited.status = "archived"
    assert edited.status == "archived"


def test_read_only_callers_leave_the_shared_memories_unchanged(storage, monkeypatch):
    import app.storage.memory as sm
    import app.mcp.builtin_tools as bt
    from app.memory import extractor, lifecycle, maintenance, prompt
    storage.save(Memory(id="m_a", content="ticket ABC-123 fixed", tags=["t"],
                        layer="preference", last_accessed="2000-01-01"))
    storage.save(Memory(id="m_b", content="beta", relations={"supports": ["m_a"]}))
    monkeypatch.setattr(sm, "get_memory_storage", lambda: storage)
    monkeypatch.setattr(bt, "is_builtin_category_enabled", lambda c: True)
    before = [m.model_dump() for m in storage.list_memories_shared(status=None)]

    assert extractor._load_existing_memories()           # control: each caller ran
    assert maintenance.find_stale_memories(storage)
    assert maintenance.get_review_summary(storage)["total_memories"] == 2
    assert lifecycle._active_identifier_index() is not None
    stable, volatile = prompt.get_memory_prompt_sections(query_texts=None)
    assert stable

    after = [m.model_dump() for m in storage.list_memories_shared(status=None)]
    assert after == before


def test_read_only_memories_falls_back_for_a_store_without_the_shared_list():
    from app.storage.memory import read_only_memories

    class Plain:
        def list_memories(self, status="active"):
            return [Memory(content=status)]

    assert [m.content for m in read_only_memories(Plain())] == ["active"]


@pytest.mark.parametrize("module,func", [
    ("app.memory.prompt", "get_memory_prompt_sections"),
    ("app.memory.extractor", "_load_existing_memories"),
    ("app.memory.maintenance", "find_stale_memories"),
    ("app.memory.maintenance", "get_review_summary"),
    ("app.memory.lifecycle", "_active_identifier_index"),
])
def test_read_only_callers_use_the_shared_list(module, func):
    import importlib
    src = inspect.getsource(getattr(importlib.import_module(module), func))
    assert "read_only_memories(" in src and "list_memories(" not in src
