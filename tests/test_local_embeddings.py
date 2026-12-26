"""Local memory embeddings (bge-small-en-v1.5 on onnxruntime), 2026-12-23.

With only an Anthropic key, Titan is unreachable and memory search was
keyword-only.  ``auto`` now picks the local model on every non-Bedrock
endpoint, downloads it in the background (never on a turn), keeps its
vectors in their own file, and converts every Titan-tuned threshold.
"""
import threading

import numpy as np
import pytest

import app.services.embedding_service as es
from app.utils import local_embeddings as le


@pytest.fixture
def fresh(monkeypatch, tmp_path):
    """Undecided backend, no provider or cache, memory dir in tmp."""
    monkeypatch.setattr(es, "_backend", None)
    monkeypatch.setattr(es, "_provider", None)
    monkeypatch.setattr(es, "_cache", None)
    monkeypatch.setattr("app.utils.paths.get_memory_dir", lambda: tmp_path)
    monkeypatch.delenv("ZIYA_EMBEDDING_PROVIDER", raising=False)
    return tmp_path


# ---------------------------------------------------------------- backend

@pytest.mark.parametrize("endpoint, expected", [
    ("bedrock", "titan"), ("anthropic", "local"), ("openai", "local"),
    ("google", "local"), ("local", "local"),
])
def test_auto_follows_endpoint(fresh, monkeypatch, endpoint, expected):
    monkeypatch.setenv("ZIYA_ENDPOINT", endpoint)
    assert es.embedding_backend() == expected


@pytest.mark.parametrize("choice, expected", [
    ("none", "none"), ("bedrock", "titan"), ("titan", "titan"), ("local", "local"),
])
def test_explicit_choice_wins_over_endpoint(fresh, monkeypatch, choice, expected):
    monkeypatch.setenv("ZIYA_ENDPOINT", "anthropic" if expected == "titan" else "bedrock")
    monkeypatch.setenv("ZIYA_EMBEDDING_PROVIDER", choice)
    assert es.embedding_backend() == expected


def test_backend_is_fixed_for_the_process(fresh, monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "anthropic")
    assert es.embedding_backend() == "local"
    monkeypatch.setenv("ZIYA_ENDPOINT", "bedrock")   # a later model switch
    assert es.embedding_backend() == "local"


# ---------------------------------------------------------------- thresholds

def test_threshold_identity_on_titan(fresh, monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "bedrock")
    assert es.similarity_threshold(0.85) == 0.85


def test_threshold_converted_on_local(fresh, monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "anthropic")
    assert es.similarity_threshold(0.55) == pytest.approx(0.768)
    assert es.similarity_threshold(0.85) == pytest.approx(0.914)
    vals = [es.similarity_threshold(t / 100) for t in range(0, 101, 5)]
    assert vals == sorted(vals), "mapping must be monotone"


def test_env_override_is_raw_default_is_converted(fresh, monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "anthropic")
    assert es.env_threshold("ZIYA_MEMORY_USE_THRESHOLD", 0.55) == pytest.approx(0.768)
    monkeypatch.setenv("ZIYA_MEMORY_USE_THRESHOLD", "0.81")
    assert es.env_threshold("ZIYA_MEMORY_USE_THRESHOLD", 0.55) == pytest.approx(0.81)


def test_call_site_uses_converted_threshold(fresh, monkeypatch):
    """Seam: lifecycle redundancy archival.  A Titan-scale 0.86 is a
    near-duplicate; on bge 0.86 is below the converted 0.914 and is not."""
    from app.memory import lifecycle
    monkeypatch.setenv("ZIYA_ENDPOINT", "anthropic")
    prop = {"id": "prop_x", "activity_count_at_proposal": 0, "corroborations": 1}
    monkeypatch.setattr(lifecycle, "_evaluate_promotion", lambda *a, **k: False)
    monkeypatch.setattr(lifecycle, "_has_response_match_signal", lambda p: True)
    current = lifecycle.ARCHIVAL_AGE_THRESHOLD + 1   # old enough, not expired
    fn = lifecycle._evaluate_archival
    assert fn(prop, current, lambda p: 0.86) is None
    assert fn(prop, current, lambda p: 0.95).startswith("redundant")


# ---------------------------------------------------------------- cache file

def test_local_cache_is_its_own_file_and_records_model(fresh, monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "anthropic")
    legacy = fresh / "embeddings.npz"
    legacy.write_bytes(b"titan vectors stay untouched")
    cache = es.get_embedding_cache()
    v = np.ones(le.DIM, np.float32) / np.sqrt(le.DIM)
    cache.put("m_1", v)
    cache.flush()
    assert legacy.read_bytes() == b"titan vectors stay untouched"
    f = fresh / f"embeddings.{le.MODEL_NAME}.npz"
    assert str(np.load(f)["model"]) == le.MODEL_NAME
    again = es.EmbeddingCache(fresh, dim=le.DIM, model=le.MODEL_NAME, filename=f.name)
    assert again.get("m_1") is not None


def test_foreign_model_or_dim_file_is_ignored(tmp_path):
    a = es.EmbeddingCache(tmp_path, dim=4, model="other-model")
    a.put("m_1", np.array([1, 0, 0, 0], np.float32)); a.flush()
    assert es.EmbeddingCache(tmp_path, dim=4, model="mine").get("m_1") is None
    assert es.EmbeddingCache(tmp_path, dim=8, model="other-model").get("m_1") is None
    assert es.EmbeddingCache(tmp_path, dim=4, model="other-model").get("m_1") is not None


def test_legacy_file_without_model_counts_as_titan(tmp_path):
    a = es.EmbeddingCache(tmp_path, dim=4)          # no model recorded
    a.put("m_1", np.array([1, 0, 0, 0], np.float32)); a.flush()
    assert es.EmbeddingCache(tmp_path, dim=4, model=es.DEFAULT_MODEL).get("m_1") is not None


# ---------------------------------------------------------------- download

class _FakeLocal(es.EmbeddingProvider):
    name = "local_bge_small"
    dim = le.DIM

    def embed_text(self, text):
        v = np.zeros(le.DIM, np.float32); v[hash(text) % le.DIM] = 1.0
        return v

    def embed_batch(self, texts):
        return [self.embed_text(t) for t in texts]


def test_missing_model_downloads_in_background_then_swaps_in(fresh, monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "anthropic")
    monkeypatch.setattr(le, "missing_dependency", lambda: None)
    monkeypatch.setattr(le.LocalBgeProvider, "load",
                        classmethod(lambda cls, download: _FakeLocal() if download else None))
    monkeypatch.setattr(le, "_download_started", False)
    backfilled = []
    monkeypatch.setattr(es, "_backfill_store_sync", lambda p: backfilled.append(p) or 0)
    done = threading.Event()
    real_activate = es._activate_local
    monkeypatch.setattr(es, "_activate_local", lambda p: (real_activate(p), done.set()))

    first = es.get_embedding_provider()
    assert isinstance(first, es.NoopProvider), "a turn must not wait for the download"
    assert done.wait(5), "download thread never activated the model"
    assert isinstance(es.get_embedding_provider(), _FakeLocal)
    assert len(backfilled) == 1


def test_offline_does_not_download(fresh, monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "anthropic")
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    monkeypatch.setattr(le, "missing_dependency", lambda: None)
    monkeypatch.setattr(le.LocalBgeProvider, "load", classmethod(lambda cls, download: None))
    started = []
    monkeypatch.setattr(le, "start_download", lambda cb: started.append(cb))
    assert isinstance(es.get_embedding_provider(), es.NoopProvider)
    assert started == []


def test_missing_runtime_library_degrades_to_keyword(fresh, monkeypatch):
    monkeypatch.setenv("ZIYA_ENDPOINT", "anthropic")
    monkeypatch.setattr(le, "missing_dependency", lambda: "onnxruntime")
    assert isinstance(es.get_embedding_provider(), es.NoopProvider)


def test_tampered_file_is_refused(monkeypatch, tmp_path):
    bad = tmp_path / "model.onnx"; bad.write_bytes(b"not the model")
    # huggingface-hub is the optional `memory` extra.
    pytest.importorskip("huggingface_hub")
    monkeypatch.setattr("huggingface_hub.hf_hub_download", lambda *a, **k: str(bad))
    monkeypatch.setattr(le, "_verified", set())
    with pytest.raises(ValueError, match="SHA-256"):
        le.model_files(download=False)


# ---------------------------------------------------------------- real model

def _real_model():
    if le.missing_dependency():
        pytest.skip("onnxruntime/tokenizers not installed")
    p = le.LocalBgeProvider.load(download=False)
    if p is None:
        pytest.skip("bge-small-en-v1.5 not in the Hub cache")
    return p


def test_real_model_vectors():
    p = _real_model()
    a, b, c, empty = p.embed_batch([
        "Ziya stores memory embeddings in a numpy file.",
        "Memory vectors in Ziya are kept in an npz file.",
        "The orbital period of Mars is about 687 days.",
        "   ",
    ])
    assert empty is None
    assert a.shape == (le.DIM,) and abs(float(np.linalg.norm(a)) - 1) < 1e-5
    assert float(a @ b) > float(a @ c) + 0.1
    assert np.allclose(p.embed_text("Ziya stores memory embeddings in a numpy file."), a, atol=1e-5)
