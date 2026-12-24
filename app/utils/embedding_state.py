"""Two facts about the memory embedding store that its callers need.

``embeddings_warm``: whether the active vector file covers the memories it
is compared against.  After a provider switch (or a first start) the file
for the new model is empty and is filled in the background.  Until it is,
a similarity search sees only the memories embedded so far: per-turn
selection picks the best of a partial set, a new fact is saved as a
duplicate because its twin has no vector yet, and links form to whatever
happens to be embedded.  Callers fall back to their keyword path while
this returns False.

``embedding_model_name``: the model whose cosine scale a recorded score is
on, so stored scores from different models are never pooled.
"""

from __future__ import annotations

import time
from typing import Callable, Iterable, Optional, Union

from app.utils.logging_utils import logger

# Share of active memories that must have a vector.  Not 1.0: a memory
# whose text cannot be embedded (empty, or refused) never gets one.
WARM_COVERAGE = 0.9
# While cold, a caller that passes no ids re-reads the store this often.
COLD_RECHECK_S = 5.0

_state = {"cache": None, "warm": False, "checked": 0.0, "logged": 0.0}


def reset() -> None:
    """Forget the latched result (tests)."""
    _state.update(cache=None, warm=False, checked=0.0, logged=0.0)


def embeddings_warm(
    active_ids: Union[None, Iterable[str], Callable[[], Iterable[str]]] = None,
) -> bool:
    """True when at least WARM_COVERAGE of the active memories have a vector.

    ``active_ids`` is the ids to check, or a callable returning them (called
    only while cold); None reads the active store.  Once warm the answer is
    kept for that cache object, since every later save embeds its own
    memory.  Any failure to check counts as warm: this guard must not be
    the thing that switches embeddings off.
    """
    try:
        from app.services.embedding_service import get_embedding_cache
        cache = get_embedding_cache()
        if _state["cache"] is cache and _state["warm"]:
            return True
        now = time.monotonic()
        if active_ids is None:
            if _state["cache"] is cache and now - _state["checked"] < COLD_RECHECK_S:
                return False
            from app.storage.memory import get_memory_storage, read_only_memories
            ids = [m.id for m in read_only_memories(get_memory_storage(), status="active")]
        else:
            ids = list(active_ids() if callable(active_ids) else active_ids)
        ids = [i for i in ids if i]
        missing = len(cache.missing_ids(ids)) if ids else 0
        warm = (len(ids) - missing) >= len(ids) * WARM_COVERAGE
        _state.update(cache=cache, warm=warm, checked=now)
        if not warm and now - _state["logged"] > 60:
            _state["logged"] = now
            logger.info(
                f"🧠 Embeddings: {len(ids) - missing}/{len(ids)} active memories have "
                f"vectors; similarity checks use keyword fallback until backfill finishes")
        return warm
    except Exception as e:  # noqa: BLE001
        logger.debug(f"embeddings_warm check failed, assuming warm: {e}")
        return True


def embedding_model_name() -> str:
    """The model whose cosine scale scores are on: the local model's name on
    the local backend, else the Titan model id (also when embeddings are
    off, so rows written before the model was recorded keep their label)."""
    from app.services import embedding_service as es
    if es.embedding_backend() == "local":
        from app.utils.local_embeddings import MODEL_NAME
        return MODEL_NAME
    try:
        from app.config.env_registry import ziya_env
        return str(ziya_env("ZIYA_EMBEDDING_MODEL", default=es.DEFAULT_MODEL) or es.DEFAULT_MODEL)
    except Exception:  # noqa: BLE001
        return es.DEFAULT_MODEL
