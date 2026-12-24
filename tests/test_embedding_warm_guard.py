"""Warm-cache guard and per-model feedback stats (2026-12-24).

After an embedding-provider switch the new model's vector file is filled
in the background.  Until it covers the store, similarity checks saw a
partial set: per-turn selection picked from it, duplicates slipped past,
links formed to whatever was embedded.  Those paths now fall back to
keyword behaviour while ``embeddings_warm`` is False.  Recorded cosine
scores carry the model, so two scales are never pooled.
"""
from types import SimpleNamespace

import numpy as np
import pytest

import app.services.embedding_service as es
from app.memory import feedback as fb
from app.utils import embedding_state as st

BGE = "bge-small-en-v1.5"


def _vec(i, dim=4):
    v = np.zeros(dim, np.float32); v[i % dim] = 1.0
    return v


@pytest.fixture
def cache(tmp_path, monkeypatch):
    c = es.EmbeddingCache(tmp_path, dim=4)
    monkeypatch.setattr(es, "get_embedding_cache", lambda: c)
    monkeypatch.setattr("app.utils.paths.get_memory_dir", lambda: tmp_path)
    st.reset()
    yield c
    st.reset()


# ------------------------------------------------------------------ guard

def test_cold_then_warm_then_latched(cache):
    ids = [f"m_{i}" for i in range(10)]
    assert st.embeddings_warm([]) is True            # nothing to cover
    st.reset()
    for i in ids[:5]:
        cache.put(i, _vec(0))
    assert st.embeddings_warm(ids) is False          # 50%
    for i in ids[5:9]:
        cache.put(i, _vec(0))
    assert st.embeddings_warm(ids) is True           # 90%
    assert st.embeddings_warm(ids + ["m_new1", "m_new2", "m_new3"]) is True   # latched


def test_new_cache_object_is_rechecked(cache, tmp_path, monkeypatch):
    cache.put("m_1", _vec(0))
    assert st.embeddings_warm(["m_1"]) is True
    other = es.EmbeddingCache(tmp_path / "other", dim=4)
    monkeypatch.setattr(es, "get_embedding_cache", lambda: other)
    assert st.embeddings_warm(["m_1"]) is False


def test_callable_ids_not_called_once_warm(cache):
    cache.put("m_1", _vec(0))
    assert st.embeddings_warm(lambda: ["m_1"]) is True
    assert st.embeddings_warm(lambda: 1 / 0) is True


def test_check_failure_counts_as_warm(monkeypatch):
    st.reset()
    monkeypatch.setattr(es, "get_embedding_cache", lambda: (_ for _ in ()).throw(RuntimeError("x")))
    assert st.embeddings_warm(["m_1"]) is True


# ------------------------------------------------------------------ seams

def test_per_turn_selection_waits_for_backfill(cache):
    from app.memory import prompt
    mems = [SimpleNamespace(id=f"m_{i}", layer="decision", content=f"fact {i}", tags=[])
            for i in range(10)]
    cache.put("m_0", _vec(0))
    core, _ = prompt._select_core_memories_by_relevance(mems, [_vec(0)])
    assert core == [], "ranked a 10%-embedded store"
    for m in mems[1:]:
        cache.put(m.id, _vec(1))
    core, _ = prompt._select_core_memories_by_relevance(mems, [_vec(0)])
    assert [m.id for m in core] == ["m_0"]


def test_comparator_uses_keywords_until_warm(cache, monkeypatch):
    from app.memory import comparator
    provider = SimpleNamespace(embed_text=lambda t: _vec(0))
    monkeypatch.setattr(es, "get_embedding_provider", lambda: provider)
    monkeypatch.setattr(es, "_backend", "titan")
    existing = [{"id": f"m_{i}", "content": f"unrelated text number {i}", "tags": []}
                for i in range(10)]
    cand = {"content": "zebra crossing", "tags": []}
    cache.put("m_0", _vec(0))
    cold = comparator.find_similar_memories(cand, existing)
    assert not any("_similarity" in m for m in cold)
    for m in existing[1:]:
        cache.put(m["id"], _vec(1))
    warm = comparator.find_similar_memories(cand, existing)
    assert [m["id"] for m in warm] == ["m_0"] and "_similarity" in warm[0]


# ------------------------------------------------------------------ stats

def test_model_name_follows_backend(monkeypatch):
    monkeypatch.setattr(es, "_backend", "local")
    assert st.embedding_model_name() == BGE
    monkeypatch.setattr(es, "_backend", "titan")
    assert st.embedding_model_name() == es.DEFAULT_MODEL


def test_scored_rows_and_signals_carry_the_model(cache, monkeypatch):
    monkeypatch.setattr(es, "_backend", "local")
    cache.put("prop_1", _vec(0))
    signals = []
    store = SimpleNamespace(
        list_open=lambda: [{"id": "prop_1"}],
        record_signal=lambda pid, name, value: signals.append(value))
    monkeypatch.setattr("app.storage.proposals.get_proposals_store", lambda: store)
    rows = []
    assert fb._score_open_proposals([_vec(0)], 0.5, rows) == 1
    assert rows[0]["model"] == BGE
    assert signals[0]["model"] == BGE


def test_summary_reports_active_model_only(cache, monkeypatch):
    fb._record_feedback_stats([
        {"memory_id": "m_1", "best_cos": 0.30, "used": False, "kind": "memory"},   # legacy: Titan
        {"memory_id": "m_2", "best_cos": 0.80, "used": True, "kind": "memory", "model": BGE},
    ])
    monkeypatch.setattr(es, "_backend", "titan")
    s = fb.feedback_stats_summary()
    assert s["model"] == es.DEFAULT_MODEL and s["count"] == 1 and s["max"] == pytest.approx(0.30)
    assert set(s["by_model"]) == {es.DEFAULT_MODEL, BGE}
    monkeypatch.setattr(es, "_backend", "local")
    s = fb.feedback_stats_summary()
    assert s["model"] == BGE and s["count"] == 1 and s["max"] == pytest.approx(0.80)


def test_daily_aggregate_keeps_models_apart(cache):
    fb._record_feedback_stats([
        {"memory_id": "m_1", "best_cos": 0.30, "used": False, "kind": "memory"},
        {"memory_id": "m_2", "best_cos": 0.80, "used": True, "kind": "memory", "model": BGE},
    ])
    (day,) = fb.load_feedback_daily().values()
    assert day["memory"]["n"] == 1 and day["memory"]["sum_cos"] == pytest.approx(0.30)
    assert day[f"memory@{BGE}"]["n"] == 1 and day[f"memory@{BGE}"]["sum_cos"] == pytest.approx(0.80)
