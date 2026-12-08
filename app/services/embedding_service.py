"""
Embedding service for the memory system.

Provides vector embeddings for semantic search, deduplication, and
clustering.  Pluggable provider architecture with Bedrock Titan as
the primary backend and graceful degradation to keyword-only search
when embeddings are unavailable.

Storage: embeddings are kept in a separate numpy .npz file to avoid
bloating the memories JSON.  Loaded lazily into memory on first search.
At 10K memories × 256-dim × float32 = 10MB resident — acceptable up
to ~100K before needing an index (HNSW/IVF).
"""

import json
import io
import os
import time
import threading
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from app.config.env_registry import ziya_env

import numpy as np

from app.utils.logging_utils import logger

# Embedding dimensions.  256 is the sweet spot: good quality, low storage.
# Titan Embed V2 supports 256, 512, 1024.
DEFAULT_DIM = 256
DEFAULT_MODEL = "amazon.titan-embed-text-v2:0"
DEFAULT_REGION = "us-east-1"

# Bounds on one embedding call (see BedrockTitanProvider._get_client).
EMBED_CONNECT_TIMEOUT_S = 5
EMBED_READ_TIMEOUT_S = 10
EMBED_MAX_ATTEMPTS = 2

# Batch size for backfill operations (avoid API throttling)
BACKFILL_BATCH_SIZE = 20
BACKFILL_BATCH_DELAY = 0.5  # seconds between batches


class EmbeddingProvider:
    """Abstract base for embedding providers."""

    def embed_text(self, text: str) -> Optional[np.ndarray]:
        """Embed a single text string.  Returns None on failure."""
        raise NotImplementedError

    def embed_batch(self, texts: List[str]) -> List[Optional[np.ndarray]]:
        """Embed multiple texts.  Default: sequential calls."""
        return [self.embed_text(t) for t in texts]

    @property
    def dim(self) -> int:
        raise NotImplementedError


class BedrockTitanProvider(EmbeddingProvider):
    """Amazon Titan Embed V2 via Bedrock invoke_model."""

    def __init__(self, region: str = None, model_id: str = None, dim: int = None,
                 aws_profile: str = None):
        self._region = region or ziya_env("ZIYA_EMBEDDING_REGION", default=DEFAULT_REGION)
        self._model_id = model_id or ziya_env("ZIYA_EMBEDDING_MODEL", default=DEFAULT_MODEL)
        self._dim = dim or ziya_env("ZIYA_EMBEDDING_DIM", default=DEFAULT_DIM)
        # Follow the same profile the main Bedrock model uses.  ZIYA_AWS_PROFILE
        # is what --profile / startup config resolve to; AWS_PROFILE is set from
        # it by app.config.environment but only once that code has run, which
        # scripts, tests and eval harnesses never do.  Falling to "default"
        # here is how embeddings silently downgraded to keyword-only.
        self._profile = (aws_profile
                         or os.environ.get("ZIYA_AWS_PROFILE")
                         or os.environ.get("AWS_PROFILE")
                         or "default")
        self._client = None
        self._warned = False

    def _get_client(self):
        if self._client is None:
            import boto3
            from botocore.config import Config
            session = boto3.Session(profile_name=self._profile)
            # An embedding answers in about 0.2 s.  With botocore's defaults
            # (60 s to connect, 60 s to read, five attempts) an endpoint that
            # accepted the connection and never answered held the caller for
            # 308 s; the callers are the four turn-start workers, so no
            # conversation could start a turn for five minutes.
            self._client = session.client(
                "bedrock-runtime", region_name=self._region,
                config=Config(connect_timeout=EMBED_CONNECT_TIMEOUT_S,
                              read_timeout=EMBED_READ_TIMEOUT_S,
                              retries={"total_max_attempts": EMBED_MAX_ATTEMPTS, "mode": "standard"}))
        return self._client

    @property
    def dim(self) -> int:
        return self._dim

    def embed_text(self, text: str) -> Optional[np.ndarray]:
        if not text or not text.strip():
            return None
        try:
            client = self._get_client()
            body = json.dumps({
                "inputText": text[:8000],  # Titan V2 limit: 8192 tokens
                "dimensions": self._dim,
            })
            response = client.invoke_model(
                modelId=self._model_id,
                body=body,
                accept="application/json",
                contentType="application/json",
            )
            result = json.loads(response["body"].read())
            vec = np.array(result["embedding"], dtype=np.float32)
            # Normalize for cosine similarity via dot product
            norm = np.linalg.norm(vec)
            if norm > 0:
                vec /= norm
            return vec
        except Exception as e:
            # An outage is not "no embedding": returning None here let a
            # memory persist without a vector and skip dedup for good.
            from app.utils.infra_errors import ServiceInfraError, is_infra_error
            if is_infra_error(e):
                raise ServiceInfraError(e, where="embed_text") from e
            if not self._warned:
                logger.warning(f"Embedding API call failed (will use keyword fallback): {e}")
                self._warned = True
            return None


class NoopProvider(EmbeddingProvider):
    """Fallback provider that returns None for all embeddings."""

    @property
    def dim(self) -> int:
        return DEFAULT_DIM

    def embed_text(self, text: str) -> Optional[np.ndarray]:
        return None


class EmbeddingCache:
    """In-memory cache of memory ID → embedding vector.

    Backed by a numpy .npz file on disk.  Loaded lazily on first access.
    Thread-safe for concurrent reads; writes are serialized via a lock.

    File format:
        embeddings.npz contains:
          - 'ids': 1-D array of memory ID strings
          - 'vectors': 2-D float32 array (n_memories × dim)
    """

    def __init__(self, memory_dir: Path, dim: int = DEFAULT_DIM):
        self._file = memory_dir / "embeddings.npz"
        self._dim = dim
        self._lock = threading.Lock()
        # Lazy-loaded state
        self._ids: Optional[List[str]] = None
        self._vectors: Optional[np.ndarray] = None  # (N, dim) float32, pre-normalized
        self._id_to_idx: Optional[Dict[str, int]] = None
        self._dirty = False

    def _ensure_loaded(self):
        """Load from disk if not yet in memory."""
        if self._ids is not None:
            return
        if self._file.exists():
            try:
                # ALE: the on-disk file may be an encrypted envelope wrapping the
                # npz bytes (embeddings derive from Critical/Restricted memory
                # content). Decrypt when the ALE magic is present; a legacy
                # cleartext .npz lacks the magic and loads directly.
                raw = self._file.read_bytes()
                from app.utils.encryption import is_encrypted, get_encryptor
                if is_encrypted(raw):
                    raw = get_encryptor().decrypt(raw)
                # allow_pickle=False is mandatory: a cleartext .npz planted by a
                # local attacker (or a world-writable ~/.ziya/memory) carries no
                # ALE magic, so is_encrypted() is False and the bytes are loaded
                # verbatim. allow_pickle=True would execute arbitrary Python from
                # a pickle reduction during load, before this try/except can react
                # (CWE-502). IDs are now saved as dtype=str (see flush), which
                # NumPy serializes natively, so pickle is never needed. A legacy
                # dtype=object cache fails to load here and is transparently
                # rebuilt by the caller — acceptable for a derived cache.
                data = np.load(io.BytesIO(raw), allow_pickle=False)
                self._ids = list(data["ids"])
                self._vectors = data["vectors"].astype(np.float32)
                self._id_to_idx = {mid: i for i, mid in enumerate(self._ids)}
                logger.debug(f"Loaded {len(self._ids)} embeddings from cache")
                return
            except Exception as e:
                logger.warning(f"Could not load embeddings cache: {e}")
        # Initialize empty
        self._ids = []
        self._vectors = np.zeros((0, self._dim), dtype=np.float32)
        self._id_to_idx = {}

    def get(self, memory_id: str) -> Optional[np.ndarray]:
        """Get the embedding for a memory ID, or None if not cached."""
        with self._lock:
            self._ensure_loaded()
            idx = self._id_to_idx.get(memory_id)
            if idx is None:
                return None
            return self._vectors[idx]

    def put(self, memory_id: str, vector: np.ndarray):
        """Store or update an embedding."""
        with self._lock:
            self._ensure_loaded()
            idx = self._id_to_idx.get(memory_id)
            if idx is not None:
                self._vectors[idx] = vector
            else:
                self._ids.append(memory_id)
                self._id_to_idx[memory_id] = len(self._ids) - 1
                self._vectors = np.vstack([self._vectors, vector.reshape(1, -1)])
            self._dirty = True

    def remove(self, memory_id: str):
        """Remove an embedding from the cache."""
        with self._lock:
            self._ensure_loaded()
            idx = self._id_to_idx.get(memory_id)
            if idx is None:
                return
            # Swap with last element for O(1) removal
            last_idx = len(self._ids) - 1
            if idx != last_idx:
                last_id = self._ids[last_idx]
                self._ids[idx] = last_id
                self._vectors[idx] = self._vectors[last_idx]
                self._id_to_idx[last_id] = idx
            self._ids.pop()
            self._vectors = self._vectors[:len(self._ids)]
            del self._id_to_idx[memory_id]
            self._dirty = True

    def retain_only(self, keep_ids: set) -> int:
        """Drop every cached vector whose id is not in ``keep_ids``.

        One O(N) rebuild instead of N swap-removals.  Returns the number
        of vectors removed; a no-op (nothing to remove) leaves the dirty
        flag untouched so no spurious flush follows.
        """
        with self._lock:
            self._ensure_loaded()
            if not self._ids:
                return 0
            keep_idx = [i for i, mid in enumerate(self._ids) if mid in keep_ids]
            removed = len(self._ids) - len(keep_idx)
            if removed == 0:
                return 0
            self._ids = [self._ids[i] for i in keep_idx]
            self._vectors = (self._vectors[keep_idx]
                             if keep_idx
                             else np.zeros((0, self._dim), dtype=np.float32))
            self._id_to_idx = {mid: i for i, mid in enumerate(self._ids)}
            self._dirty = True
            return removed

    def search(self, query_vec: np.ndarray, top_k: int = 10,
               exclude_ids: Optional[set] = None,
               include_ids: Optional[set] = None) -> List[Tuple[str, float]]:
        """Find the top-K most similar memory IDs by cosine similarity.

        Returns list of (memory_id, similarity_score) tuples, descending.
        ``include_ids`` restricts ranking to that set (an allow-list);
        ``exclude_ids`` removes ids from consideration.  Both may be
        given; exclusion is applied after inclusion.
        """
        with self._lock:
            self._ensure_loaded()
            if len(self._ids) == 0:
                return []
            # Dot product = cosine similarity (vectors are pre-normalized)
            scores = self._vectors @ query_vec
            if include_ids is not None:
                for mid, idx in self._id_to_idx.items():
                    if mid not in include_ids:
                        scores[idx] = -1.0
            if exclude_ids:
                for mid, idx in self._id_to_idx.items():
                    if mid in exclude_ids:
                        scores[idx] = -1.0
            # argpartition is O(N) vs O(N log N) for full sort
            k = min(top_k, len(self._ids))
            top_indices = np.argpartition(scores, -k)[-k:]
            # Sort just the top-K
            top_indices = top_indices[np.argsort(scores[top_indices])[::-1]]
            return [(self._ids[i], float(scores[i])) for i in top_indices
                    if scores[i] > 0]

    def flush(self):
        """Write cache to disk if dirty."""
        from app.utils.paths import memory_writes_allowed
        if not memory_writes_allowed():
            # Reference-set run: vectors computed this run stay in memory.
            return
        with self._lock:
            if not self._dirty or self._ids is None:
                return
            try:
                self._file.parent.mkdir(parents=True, exist_ok=True)
                # Serialize the npz to an in-memory buffer, then write through
                # ALE. Embedding vectors are a lossy derivative of Critical/
                # Restricted memory content, so they get the same at-rest
                # protection as memories.json (category "session_data"). When
                # ALE is disabled, encrypt() returns the bytes unchanged, so a
                # plain loadable .npz is written (backward compatible).
                buf = io.BytesIO()
                np.savez(buf,
                         # dtype=str stores IDs as a native fixed-width Unicode
                         # array (<U…) that NumPy serializes without pickle, so
                         # the cache can be loaded with allow_pickle=False. IDs
                         # are plain strings, so no object dtype is needed.
                         ids=np.array(self._ids, dtype=str),
                         vectors=self._vectors)
                payload = buf.getvalue()
                from app.utils.encryption import get_encryptor
                enc = get_encryptor()
                if enc.is_enabled("session_data"):
                    payload = enc.encrypt(payload, "session_data")
                tmp = self._file.with_suffix(".tmp.npz")
                tmp.write_bytes(payload)
                tmp.replace(self._file)
                self._dirty = False
                logger.debug(f"Flushed {len(self._ids)} embeddings to disk")
            except Exception as e:
                logger.error(f"Failed to flush embeddings: {e}")

    @property
    def count(self) -> int:
        with self._lock:
            self._ensure_loaded()
            return len(self._ids)

    def missing_ids(self, all_ids: List[str]) -> List[str]:
        """Return memory IDs that are not in the cache."""
        with self._lock:
            self._ensure_loaded()
            return [mid for mid in all_ids if mid not in self._id_to_idx]


# -- Module-level singleton --------------------------------------------------

_provider: Optional[EmbeddingProvider] = None
_cache: Optional[EmbeddingCache] = None
_init_lock = threading.Lock()


def _resolve_provider() -> EmbeddingProvider:
    """Create the appropriate embedding provider based on configuration."""
    choice = ziya_env("ZIYA_EMBEDDING_PROVIDER", default="auto").lower()
    if choice == "none":
        return NoopProvider()
    if choice in ("bedrock", "titan", "auto"):
        try:
            provider = BedrockTitanProvider()
            # Quick smoke test
            vec = provider.embed_text("test")
            if vec is not None:
                logger.info(f"Embedding provider: Bedrock Titan ({provider._dim}-dim)")
                return provider
        except Exception as e:
            logger.info(f"Bedrock embedding unavailable: {e}")
    logger.warning(
        "Embedding provider: disabled (keyword search only) — memory dedup, "
        "corroboration, contradiction detection and semantic search are degraded. "
        f"Profile tried: {os.environ.get('ZIYA_AWS_PROFILE') or os.environ.get('AWS_PROFILE') or 'default'}")
    return NoopProvider()


def get_embedding_provider() -> EmbeddingProvider:
    global _provider
    with _init_lock:
        if _provider is None:
            _provider = _resolve_provider()
    return _provider


def get_embedding_cache() -> EmbeddingCache:
    global _cache
    with _init_lock:
        if _cache is None:
            from app.utils.paths import get_memory_dir
            memory_dir = get_memory_dir()
            dim = ziya_env("ZIYA_EMBEDDING_DIM", default=DEFAULT_DIM)
            _cache = EmbeddingCache(memory_dir, dim=dim)
    return _cache


def embed_and_cache(memory_id: str, content: str) -> Optional[np.ndarray]:
    """Embed a memory's content and store in cache.  Returns the vector."""
    provider = get_embedding_provider()
    if isinstance(provider, NoopProvider):
        return None
    vec = provider.embed_text(content)
    if vec is not None:
        cache = get_embedding_cache()
        cache.put(memory_id, vec)
        cache.flush()
    return vec


def semantic_search(query: str, top_k: int = 10,
                    exclude_ids: Optional[set] = None,
                    include_ids: Optional[set] = None) -> List[Tuple[str, float]]:
    """Embed query and return top-K similar memory IDs with scores."""
    provider = get_embedding_provider()
    if isinstance(provider, NoopProvider):
        return []
    query_vec = provider.embed_text(query)
    if query_vec is None:
        return []
    cache = get_embedding_cache()
    return cache.search(query_vec, top_k=top_k, exclude_ids=exclude_ids,
                        include_ids=include_ids)


def remove_embedding(memory_id: str):
    """Remove an embedding from the cache (on memory delete)."""
    cache = get_embedding_cache()
    cache.remove(memory_id)
    cache.flush()


async def backfill_embeddings(memory_ids_and_content: List[Tuple[str, str]],
                              progress_callback=None) -> int:
    """Embed all memories that lack vectors.  Returns count embedded.

    Each ``embed_text`` is a synchronous Bedrock HTTP round-trip.  This
    coroutine runs on the server's event loop at startup
    (``_initialize_memory_background``), so calling the provider inline
    parked the loop in ``ssl.read`` once per missing vector -- thousands of
    times on a mature install -- and no request was served meanwhile (the
    startup "limbo": empty sidebar, config dialogs that never open).  Each
    batch now runs in a worker thread; the loop only does the bookkeeping.
    """
    import asyncio
    provider = await asyncio.to_thread(get_embedding_provider)
    if isinstance(provider, NoopProvider):
        return 0
    cache = get_embedding_cache()
    embedded = 0
    total = len(memory_ids_and_content)

    def _embed_batch(batch):
        n = 0
        for mid, content in batch:
            vec = provider.embed_text(content)
            if vec is not None:
                cache.put(mid, vec)
                n += 1
        cache.flush()
        return n

    for i in range(0, total, BACKFILL_BATCH_SIZE):
        batch = memory_ids_and_content[i:i + BACKFILL_BATCH_SIZE]
        embedded += await asyncio.to_thread(_embed_batch, batch)
        if progress_callback:
            progress_callback(min(i + BACKFILL_BATCH_SIZE, total), total)
        if i + BACKFILL_BATCH_SIZE < total:
            await asyncio.sleep(BACKFILL_BATCH_DELAY)
    logger.info(f"Backfill complete: {embedded}/{total} memories embedded")
    return embedded
