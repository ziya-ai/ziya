"""
Memory maintenance — Phase 2 automatic structure and upkeep.

Algorithmic routines that keep the memory system organized without
user intervention:

  - Auto-placement: file new memories into the mind-map by tag overlap
  - Cell division: split oversized nodes into focused children
  - Cross-link discovery: connect nodes in different branches that
    share tags
  - Staleness detection: flag memories not accessed recently

Called from memory_save tool (on every save) and from the periodic
review API endpoint.
"""

import asyncio
import json
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from collections import Counter

from app.utils.logging_utils import logger

# Thresholds (tunable)
CELL_DIVISION_THRESHOLD = 12   # memories per node before considering split
CELL_DIVISION_MIN_CLUSTER = 4  # minimum memories sharing a tag to form a child
STALE_DAYS = 90                # days since last access → stale
CROSS_LINK_MIN_OVERLAP = 2     # minimum shared tags to create a cross-link
CLEANUP_INTERVAL_HOURS = 24    # minimum hours between periodic cleanup runs
CLEANUP_MIN_MEMORIES = 10      # don't bother cleaning if fewer than this
CLEANUP_MIN_NEW_SINCE = 5      # only clean if this many memories added since last run
AUTO_LINK_TOP_K = 5            # how many similar memories to consider for linking
AUTO_LINK_MIN_SIMILARITY = 0.75  # minimum cosine similarity to create a link
AUTO_LINK_STRONG_SIMILARITY = 0.88  # above this = "elaborates" relation
TAG_ENRICHMENT_MIN_SIMILARITY = 0.80  # minimum to propagate tags
# Node-level cross-linking by embedding centroid (Option C).  Tag overlap
# (CROSS_LINK_MIN_OVERLAP) rarely fires because bootstrap assigns mostly
# distinct tags per domain, so cross-links stayed at 0.  Centroid cosine
# catches semantically-related domains regardless of literal tag overlap.
# Tunable via ZIYA_NODE_CROSS_LINK_SIMILARITY.
NODE_CROSS_LINK_MIN_SIMILARITY = 0.62

# Interference-based forgetting (relevance aging, NOT compliance deletion).
# Redundant memories (high cosine overlap with newer/similar active memories)
# accrue an interference score; the opportunistic-decay gate in
# memory_tools.py then archives them on an ACCELERATED window instead of the
# normal 90-day idle window.  Archive is reversible (restorable in the Memory
# Browser) — never a hard delete.  Retroactive (0.6) > proactive (0.4) weight
# encodes the finding that newer learning disrupts older traces: when two
# memories collide the OLDER one accrues more interference and ages first.
INTERFERENCE_MIN_SIMILARITY = 0.85   # tunable via ZIYA_MEMORY_INTERFERENCE_SIMILARITY
INTERFERENCE_RETROACTIVE_WEIGHT = 0.6
INTERFERENCE_PROACTIVE_WEIGHT = 0.4


from app.utils.memory_pause import guarded as _pause_guarded


@_pause_guarded("maintenance")
def run_post_save_maintenance(memory_id: str) -> Dict[str, any]:
    """Run after every memory_save.  Lightweight — O(nodes × tags)."""
    from app.storage.memory import get_memory_storage
    store = get_memory_storage()

    results: Dict[str, any] = {"placed": None, "divided": [], "cross_linked": [],
                                "linked": [], "enriched": [], "repaired": None}

    memory = store.get(memory_id)
    if not memory:
        return results

    # 0. Referential integrity: drop refs to deleted memories, prune
    #    ghost-only nodes, place strays.  Cheap when the store is clean.
    try:
        results["repaired"] = store.repair_mindmap()
    except Exception as e:
        logger.debug(f"Mind-map repair failed (non-fatal): {e}")

    # 1. Auto-place into best mind-map node
    placed = store.place_memory_in_mindmap(memory)
    results["placed"] = placed

    # 2. Check if the placed node needs cell division
    if placed:
        divided = maybe_divide_node(store, placed)
        results["divided"] = divided

    # 3. Discover cross-links for the node this memory landed in
    target_node_id = placed or memory.scope.domain_node
    if target_node_id:
        links = discover_cross_links(store, target_node_id)
        results["cross_linked"] = links

    # 4. Auto-link by embedding -- disabled 2026-11-09.  It stamped
    # "elaborates"/"supports" on every save at cosine >= 0.75 (75k of the
    # 112k live edges) into Memory.relations, a field no reader consumes; a
    # blind judge rated "supports" edges 16% precise.  See the Phase 2 note
    # in organizer.reorganize.  _auto_link_by_embedding stays callable.
    results["linked"] = []

    # 5. Enrich: propagate tags to related memories
    try:
        enriched = _enrich_related_tags(store, memory)
        results["enriched"] = enriched
    except Exception as e:
        logger.debug(f"Tag enrichment failed (non-fatal): {e}")

    # 6. Auto-trigger reorganization if orphan count exceeds threshold
    try:
        from app.memory.organizer import should_auto_organize
        if should_auto_organize(store):
            from app.memory.organizer import reorganize
            logger.info("🗺️ Auto-organize triggered: orphan threshold exceeded")
            # Fire-and-forget with error logging — don't block the save
            async def _bg_organize():
                try:
                    await reorganize(store)
                    logger.info("🗺️ Auto-organize completed successfully")
                except Exception as e:
                    logger.error(f"🗺️ Auto-organize failed: {e}")
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(_bg_organize())
            except RuntimeError:
                logger.debug("No running event loop for auto-organize — skipping")
    except Exception as e:
        logger.debug(f"Auto-organize check failed (non-fatal): {e}")

    # 5. Periodic cleanup — runs at most once per CLEANUP_INTERVAL_HOURS
    try:
        _maybe_periodic_cleanup(store)
    except Exception as e:
        logger.debug(f"Periodic cleanup check failed (non-fatal): {e}")

    return results


def _get_cleanup_state_file() -> Path:
    """Path to the cleanup gate state file."""
    from app.utils.paths import get_ziya_home
    return get_ziya_home() / "memory" / ".cleanup_state.json"


def _read_cleanup_state() -> Dict[str, any]:
    """Read the last cleanup timestamp and memory count."""
    state_file = _get_cleanup_state_file()
    if not state_file.exists():
        return {"last_run": 0, "memory_count_at_last_run": 0}
    try:
        return json.loads(state_file.read_text())
    except (json.JSONDecodeError, OSError):
        return {"last_run": 0, "memory_count_at_last_run": 0}


def _write_cleanup_state(memory_count: int) -> None:
    """Record that cleanup just ran."""
    state_file = _get_cleanup_state_file()
    try:
        state_file.write_text(json.dumps({
            "last_run": time.time(),
            "memory_count_at_last_run": memory_count,
        }))
    except OSError as e:
        logger.debug(f"Could not write cleanup state: {e}")


def _maybe_periodic_cleanup(store) -> None:
    """Check if periodic cleanup is due and fire it if so.

    Gates:
    1. At least CLEANUP_INTERVAL_HOURS since last run
    2. At least CLEANUP_MIN_MEMORIES active memories
    3. At least CLEANUP_MIN_NEW_SINCE new memories since last run
    4. Not already running (via organize_task_status)
    """
    state = _read_cleanup_state()
    hours_since = (time.time() - state["last_run"]) / 3600

    if hours_since < CLEANUP_INTERVAL_HOURS:
        return

    active_count = len(store.list_memories(status="active"))
    if active_count < CLEANUP_MIN_MEMORIES:
        return

    new_since = active_count - state.get("memory_count_at_last_run", 0)
    if new_since < CLEANUP_MIN_NEW_SINCE:
        return

    # Check if organize is already running
    try:
        from app.api.memory import _organize_task_status
        if _organize_task_status.get("running"):
            return
    except ImportError:
        pass

    logger.info(
        f"🧹 Periodic cleanup triggered: {hours_since:.0f}h since last run, "
        f"{new_since} new memories since last cleanup"
    )

    async def _bg_cleanup():
        try:
            from app.memory.organizer import cleanup_corpus
            result = await cleanup_corpus(store)
            _write_cleanup_state(len(store.list_memories(status="active")))
            removed = result.get("removed", 0)
            merged = result.get("merged", 0)
            if removed or merged:
                logger.info(f"🧹 Periodic cleanup complete: {removed} removed, {merged} merged")
            else:
                logger.debug("🧹 Periodic cleanup: nothing to clean")
        except Exception as e:
            logger.error(f"🧹 Periodic cleanup failed: {e}")

    try:
        loop = asyncio.get_running_loop()
        loop.create_task(_bg_cleanup())
    except RuntimeError:
        logger.debug("No running event loop for periodic cleanup — skipping")


def _auto_link_by_embedding(store, memory) -> List[Tuple[str, str, str]]:
    """Find semantically similar memories and create typed relations.

    For each similar memory found via embedding cosine similarity:
    - >0.88: "elaborates" (very similar = likely adds detail to same topic)
    - 0.75–0.88: "supports" (related but distinct perspectives)

    Returns list of (source_id, relation_type, target_id) triples created.
    Only creates links that don't already exist.
    """
    try:
        from app.services.embedding_service import (
            get_embedding_provider, get_embedding_cache, NoopProvider
        )
        provider = get_embedding_provider()
        if isinstance(provider, NoopProvider):
            return []

        from app.utils.embedding_state import embeddings_warm
        from app.storage.memory import read_only_memories
        if not embeddings_warm(lambda: [m.id for m in read_only_memories(store)]):
            return []  # vector file still being backfilled
        cache = get_embedding_cache()
        vec = cache.get(memory.id)
        if vec is None:
            # Memory was just saved but not yet embedded (race condition)
            vec = provider.embed_text(memory.content)
            if vec is None:
                return []

        # Find similar memories, excluding self
        similar = cache.search(vec, top_k=AUTO_LINK_TOP_K + 1,
                               exclude_ids={memory.id})
        if not similar:
            return []

        from app.services.embedding_service import similarity_threshold
        link_min = similarity_threshold(AUTO_LINK_MIN_SIMILARITY)
        link_strong = similarity_threshold(AUTO_LINK_STRONG_SIMILARITY)
        created: List[Tuple[str, str, str]] = []
        for target_id, score in similar:
            if score < link_min:
                break  # Sorted descending, everything after is lower

            # Determine relation type based on similarity strength
            if score >= link_strong:
                rel_type = "elaborates"
            else:
                rel_type = "supports"

            # Add forward link: new memory → existing
            if rel_type not in memory.relations:
                memory.relations[rel_type] = []
            if target_id not in memory.relations[rel_type]:
                memory.relations[rel_type].append(target_id)
                created.append((memory.id, rel_type, target_id))

            # Add reverse link: existing → new memory
            target_mem = store.get(target_id)
            if target_mem:
                reverse_type = "elaborates" if rel_type == "elaborates" else "supports"
                if reverse_type not in target_mem.relations:
                    target_mem.relations[reverse_type] = []
                if memory.id not in target_mem.relations[reverse_type]:
                    target_mem.relations[reverse_type].append(memory.id)
                    store.save(target_mem)

        if created:
            store.save(memory)
            logger.info(
                f"🔗 AUTO_LINK: {memory.id} linked to {len(created)} memories "
                f"({', '.join(f'{t}→{tid[:10]}' for _, t, tid in created[:3])})"
            )
        return created

    except Exception as e:
        logger.debug(f"Auto-link failed: {e}")
        return []


def _enrich_related_tags(store, memory) -> List[str]:
    """Propagate tags from a new memory to highly similar existing memories.

    When a new memory shares >0.80 cosine similarity with an existing memory,
    any tags on the new memory that the existing memory lacks are added.
    This enables tag-based queries to find related content that was tagged
    differently across sessions.

    Returns list of memory IDs whose tags were enriched.
    """
    if not memory.tags:
        return []

    try:
        from app.services.embedding_service import (
            get_embedding_provider, get_embedding_cache, NoopProvider
        )
        provider = get_embedding_provider()
        if isinstance(provider, NoopProvider):
            return []

        from app.utils.embedding_state import embeddings_warm
        from app.storage.memory import read_only_memories
        if not embeddings_warm(lambda: [m.id for m in read_only_memories(store)]):
            return []  # vector file still being backfilled
        cache = get_embedding_cache()
        vec = cache.get(memory.id)
        if vec is None:
            return []

        similar = cache.search(vec, top_k=AUTO_LINK_TOP_K,
                               exclude_ids={memory.id})
        if not similar:
            return []

        new_tags = set(t.lower() for t in memory.tags)
        enriched_ids = []
        # tags to add, by memory id; written below in one store write
        # (a save() per neighbour rewrote the whole store each time).
        additions: Dict[str, List[str]] = {}

        from app.services.embedding_service import similarity_threshold
        enrich_min = similarity_threshold(TAG_ENRICHMENT_MIN_SIMILARITY)
        for target_id, score in similar:
            if score < enrich_min:
                break

            target_mem = store.get(target_id)
            if not target_mem:
                continue

            existing_tags = set(t.lower() for t in target_mem.tags)
            new_for_target = new_tags - existing_tags

            if new_for_target and len(existing_tags) < 6:
                # Add up to 2 new tags to avoid tag explosion
                additions[target_id] = list(new_for_target)[:2]
                enriched_ids.append(target_id)

        if additions:
            patch_many = getattr(store, "patch_many", None)
            if patch_many is not None:
                def _adder(to_add: List[str]):
                    def apply(rec: dict) -> None:
                        rec["tags"] = list(set((rec.get("tags") or []) + to_add))
                    return apply
                patch_many({mid: _adder(tags) for mid, tags in additions.items()})
            else:
                for mid, to_add in additions.items():
                    target_mem = store.get(mid)
                    if target_mem:
                        target_mem.tags = list(set(target_mem.tags + to_add))
                        store.save(target_mem)

        if enriched_ids:
            logger.info(
                f"🏷️ TAG_ENRICH: {memory.id} propagated tags to {len(enriched_ids)} "
                f"similar memories"
            )
        return enriched_ids

    except Exception as e:
        logger.debug(f"Tag enrichment failed: {e}")
        return []


def maybe_divide_node(store, node_id: str) -> List[str]:
    """If a node has too many memories, split by tag cluster.

    Returns list of newly created child node IDs.
    """
    from app.models.memory import MindMapNode

    node = store.get_mindmap_node(node_id)
    if not node or len(node.memory_refs) < CELL_DIVISION_THRESHOLD:
        return []

    # §3.6 depth guard: only roots divide.  A child dividing would create a
    # grandchild, violating the depth <= 2 invariant.
    if node.parent is not None:
        return []

    # Load all memories in this node
    memories = []
    for mid in node.memory_refs:
        m = store.get(mid)
        if m:
            memories.append(m)

    if len(memories) < CELL_DIVISION_THRESHOLD:
        return []

    # Find tag clusters: tags that appear in >= CELL_DIVISION_MIN_CLUSTER memories
    tag_counter: Counter = Counter()
    mem_by_tag: Dict[str, List[str]] = {}
    for m in memories:
        for tag in m.tags:
            t = tag.lower()
            tag_counter[t] += 1
            mem_by_tag.setdefault(t, []).append(m.id)

    # Exclude tags that are already the node's own tags (too broad)
    node_tags = {t.lower() for t in node.tags}
    candidates = [
        (tag, mids)
        for tag, mids in mem_by_tag.items()
        if len(mids) >= CELL_DIVISION_MIN_CLUSTER and tag not in node_tags
    ]

    if not candidates:
        return []

    # Pick the strongest cluster (most memories)
    candidates.sort(key=lambda x: len(x[1]), reverse=True)
    best_tag, best_mids = candidates[0]

    # §3.6 occupancy guard: the new child must hold at least
    # max(CELL_DIVISION_MIN_CLUSTER, MIN_NODE_OCCUPANCY) memories, AND the
    # parent must retain at least MIN_NODE_OCCUPANCY after the split — never
    # split in a way that leaves either side under-occupied.
    from app.memory.organizer import MIN_NODE_OCCUPANCY
    if len(best_mids) < max(CELL_DIVISION_MIN_CLUSTER, MIN_NODE_OCCUPANCY):
        return []
    if len(memories) - len(best_mids) < MIN_NODE_OCCUPANCY:
        return []

    # Create child node
    child_id = f"{node_id}-{best_tag}"
    # Check if this child already exists (idempotent)
    existing = store.get_mindmap_node(child_id)
    if existing:
        return []

    child = MindMapNode(
        id=child_id,
        handle=f"{best_tag.replace('-', ' ').title()} — {len(best_mids)} related memories",
        parent=node_id,
        tags=[best_tag] + list(node_tags)[:3],
        memory_refs=list(set(best_mids)),
    )
    store.save_mindmap_node(child)

    # Remove migrated refs from parent
    remaining_refs = [mid for mid in node.memory_refs if mid not in best_mids]
    node.memory_refs = remaining_refs
    if child_id not in node.children:
        node.children.append(child_id)
    store.save_mindmap_node(node)

    # Update migrated memories' scope.domain_node, in one store write.
    # A save() per memory rewrote the whole store (12.7 MB) each time.
    set_domain = getattr(store, "_set_domain_nodes", None)
    if set_domain is not None:
        set_domain({mid: child_id for mid in set(best_mids)})
    else:
        for mid in best_mids:
            m = store.get(mid)
            if m:
                m.scope.domain_node = child_id
                store.save(m)

    logger.info(
        f"🔀 CELL_DIVISION: Split '{node_id}' → new child '{child_id}' "
        f"with {len(best_mids)} memories (tag: {best_tag})"
    )
    return [child_id]


def _same_branch_ids(store, node_id: str) -> Set[str]:
    """Return the set of node ids in the same branch as node_id (the node
    itself, all ancestors, all descendants).  Cross-links are only created
    between DIFFERENT branches, so these are excluded as candidates.

    Extracted so the tag-overlap and embedding-centroid cross-linkers share
    one definition of "same branch" and can't drift apart.
    """
    ancestors: Set[str] = set()
    cur = node_id
    for _ in range(20):
        n = store.get_mindmap_node(cur)
        if not n or not n.parent:
            break
        ancestors.add(n.parent)
        cur = n.parent

    descendants: Set[str] = set()

    def _collect_desc(nid: str, depth: int = 0):
        if depth > 20:
            return
        n = store.get_mindmap_node(nid)
        if not n:
            return
        for cid in n.children:
            descendants.add(cid)
            _collect_desc(cid, depth + 1)

    _collect_desc(node_id)
    return ancestors | descendants | {node_id}


def _node_centroid(cache, node):
    """Mean of the (pre-normalized) embeddings of a node's member memories,
    re-normalized to unit length.  None when the node has no embedded
    members — those nodes can't participate in centroid similarity.
    """
    if not node.memory_refs:
        return None
    import numpy as np
    vecs = []
    for mid in node.memory_refs:
        v = cache.get(mid)
        if v is not None:
            vecs.append(v)
    if not vecs:
        return None
    centroid = np.mean(np.vstack(vecs), axis=0)
    norm = np.linalg.norm(centroid)
    if norm == 0:
        return None
    return centroid / norm


def discover_cross_links_by_embedding(store, node_id: str, centroid_cache=None) -> List[Tuple[str, str]]:
    """Cross-link nodes whose memory-centroid cosine similarity meets the
    threshold, regardless of literal tag overlap (Option C).

    Complements discover_cross_links (tag overlap): both are additive and
    skip pairs already linked.  No-op when the embedding provider is the
    Noop (embeddings disabled).  centroid_cache lets a caller iterating all
    nodes (reorganize) compute each centroid once instead of O(N^2) times.

    Returns list of (node_id, linked_node_id) pairs added.
    """
    try:
        from app.services.embedding_service import (
            get_embedding_provider, get_embedding_cache, NoopProvider
        )
        provider = get_embedding_provider()
        if isinstance(provider, NoopProvider):
            return []
        cache = get_embedding_cache()
    except Exception as e:
        logger.debug(f"Embedding cross-link unavailable: {e}")
        return []

    node = store.get_mindmap_node(node_id)
    if not node:
        return []

    if centroid_cache is None:
        centroid_cache = {}

    def _centroid_for(n):
        if n.id not in centroid_cache:
            centroid_cache[n.id] = _node_centroid(cache, n)
        return centroid_cache[n.id]

    my_centroid = _centroid_for(node)
    if my_centroid is None:
        return []

    import numpy as np
    from app.services.embedding_service import env_threshold
    threshold = env_threshold("ZIYA_NODE_CROSS_LINK_SIMILARITY", NODE_CROSS_LINK_MIN_SIMILARITY)
    same_branch = _same_branch_ids(store, node_id)
    added: List[Tuple[str, str]] = []
    for other in store.list_mindmap_nodes():
        if other.id in same_branch:
            continue
        if other.id in (node.cross_links or []):
            continue
        oc = _centroid_for(other)
        if oc is None:
            continue
        sim = float(np.dot(my_centroid, oc))
        if sim >= threshold:
            node.cross_links = list(set((node.cross_links or []) + [other.id]))
            other.cross_links = list(set((other.cross_links or []) + [node_id]))
            store.save_mindmap_node(node)
            store.save_mindmap_node(other)
            added.append((node_id, other.id))
            logger.info(f"🔗 CROSS_LINK(embed): {node_id} ↔ {other.id} (sim={sim:.2f})")
    return added


def discover_cross_links(
    store,
    node_id: str,
    node_list: Optional[List["MindMapNode"]] = None,
    branch_cache: Optional[Dict[str, Set[str]]] = None,
) -> List[Tuple[str, str]]:
    """Find nodes in other branches that share tags with this node.

    Returns list of (node_id, linked_node_id) pairs that were added.

    PenPal #53 (CWE-400, O(n^2) memory maintenance): whole-corpus callers
    (``cleanup_corpus``, the ``/api/memory`` maintenance pass) invoke this once
    per node inside their own node loop. Each call re-listed every node from
    disk (``list_mindmap_nodes`` → JSON read + decrypt) and recomputed
    ``_same_branch_ids`` (up to ~40 ``get_mindmap_node`` disk reads), making the
    pass O(n^2) in disk I/O + decryptions. Two optional injected caches let the
    caller amortize that shared work across the loop — mirroring how
    ``discover_cross_links_by_embedding`` already takes a shared centroid cache:

      - ``node_list``: a preloaded candidate list (tags are immutable during a
        cross-link pass, so a cached list is safe; ``cross_links`` writes are
        ``set()``-guarded, so a stale ``other`` at worst causes a redundant
        idempotent save, never an incorrect link).
      - ``branch_cache``: memoizes ``_same_branch_ids`` per node id.

    Both default to ``None`` (self-contained per-call behavior) so single-node
    callers (``run_post_save_maintenance``) are unchanged.
    """
    node = store.get_mindmap_node(node_id)
    if not node or not node.tags:
        return []

    node_tags = {t.lower() for t in node.tags}
    all_nodes = node_list if node_list is not None else store.list_mindmap_nodes()
    added: List[Tuple[str, str]] = []

    if branch_cache is not None:
        same_branch = branch_cache.get(node_id)
        if same_branch is None:
            same_branch = _same_branch_ids(store, node_id)
            branch_cache[node_id] = same_branch
    else:
        same_branch = _same_branch_ids(store, node_id)

    for other in all_nodes:
        if other.id in same_branch:
            continue
        if other.id in (node.cross_links or []):
            continue
        other_tags = {t.lower() for t in other.tags}
        overlap = node_tags & other_tags
        if len(overlap) >= CROSS_LINK_MIN_OVERLAP:
            node.cross_links = list(set((node.cross_links or []) + [other.id]))
            other.cross_links = list(set((other.cross_links or []) + [node_id]))
            store.save_mindmap_node(node)
            store.save_mindmap_node(other)
            added.append((node_id, other.id))
            logger.info(f"🔗 CROSS_LINK: {node_id} ↔ {other.id} (shared: {overlap})")

    return added


def _memory_age_days(m) -> float:
    """Day-granularity age from the memory's created date.  Falls back to 0
    (treated as newest) on unparseable dates, matching the decay gate's
    tolerance."""
    try:
        return (time.time() - time.mktime(time.strptime(m.created, "%Y-%m-%d"))) / 86400.0
    except (ValueError, TypeError, OverflowError):
        return 0.0


def stamp_interference_scores(store) -> Dict[str, Any]:
    """Compute and persist interference_score for every active memory.

    Interference(mi) = Σ_j w_ij · sim(mi, mj) over active mj != mi with
    sim >= INTERFERENCE_MIN_SIMILARITY, where w_ij is retroactive (0.6) when
    mj is NEWER than mi (new learning disrupts old) and proactive (0.4) when
    mj is older.  Cosine == dot product (cache vectors are pre-normalized).

    Stamps Memory.interference_score in place via save_many.  No-ops cleanly
    when embeddings are disabled (Noop provider) or no memory has a vector —
    in that case every score is reset to 0.0 so a stale stamp can't linger.

    Returns a summary dict for the organize-history log.
    """
    summary = {"scored": 0, "high_interference": 0, "skipped": False}
    try:
        from app.services.embedding_service import (
            get_embedding_provider, get_embedding_cache, NoopProvider,
        )
        provider = get_embedding_provider()
        if isinstance(provider, NoopProvider):
            summary["skipped"] = True
            return summary
        cache = get_embedding_cache()
    except Exception as e:
        logger.debug(f"Interference scoring unavailable: {e}")
        summary["skipped"] = True
        return summary

    from app.services.embedding_service import env_threshold
    threshold = env_threshold("ZIYA_MEMORY_INTERFERENCE_SIMILARITY",
                              INTERFERENCE_MIN_SIMILARITY)

    active = store.list_memories(status="active")
    if len(active) < 2:
        # Nothing can interfere with itself; clear any stale stamps.
        changed = [m for m in active if (m.interference_score or 0.0) != 0.0]
        for m in changed:
            m.interference_score = 0.0
        if changed:
            store.save_many(changed)
        return summary

    import numpy as np
    vecs = []
    rows = []  # (memory, age_days) aligned with vecs
    for m in active:
        v = cache.get(m.id)
        if v is not None:
            vecs.append(v)
            rows.append((m, _memory_age_days(m)))
    if len(vecs) < 2:
        changed = [m for m in active if (m.interference_score or 0.0) != 0.0]
        for m in changed:
            m.interference_score = 0.0
        if changed:
            store.save_many(changed)
        return summary

    matrix = np.stack(vecs).astype(np.float32)      # (N, dim), pre-normalized
    ages = np.array([age for _, age in rows], dtype=np.float64)
    sim = matrix @ matrix.T                          # (N, N) cosine
    np.fill_diagonal(sim, 0.0)
    # newer[i, j] True when j is NEWER than i (smaller age == newer).
    newer = ages[None, :] < ages[:, None]
    weights = np.where(newer, INTERFERENCE_RETROACTIVE_WEIGHT,
                       INTERFERENCE_PROACTIVE_WEIGHT)
    mask = sim >= threshold
    contrib = np.where(mask, weights * sim, 0.0)
    scores = contrib.sum(axis=1)

    changed = []
    for (m, _age), score in zip(rows, scores):
        new_score = round(float(score), 4)
        if abs((m.interference_score or 0.0) - new_score) > 1e-6:
            m.interference_score = new_score
            changed.append(m)
        if new_score > 0.0:
            summary["high_interference"] += 1
        summary["scored"] += 1
    # Reset stamps on memories that had no cached vector this pass so a
    # later embedding removal can't strand a stale high score.
    scored_ids = {m.id for m, _ in rows}
    for m in active:
        if m.id not in scored_ids and (m.interference_score or 0.0) != 0.0:
            m.interference_score = 0.0
            changed.append(m)
    if changed:
        store.save_many(changed)
    logger.info(
        f"🧮 Interference scoring: {summary['scored']} scored, "
        f"{summary['high_interference']} with measurable interference"
    )
    return summary


def find_stale_memories(store, days: int = STALE_DAYS) -> List[dict]:
    """Return memories not accessed in the last N days."""
    from app.storage.memory import read_only_memories
    cutoff = time.strftime("%Y-%m-%d", time.gmtime(time.time() - days * 86400))
    stale = []
    for m in read_only_memories(store, status="active"):
        if m.last_accessed < cutoff:
            stale.append({
                "id": m.id,
                "content": m.content[:100],
                "layer": m.layer,
                "last_accessed": m.last_accessed,
                "tags": m.tags,
            })
    return stale


def get_review_summary(store) -> Dict[str, any]:
    """Build a review summary: stale memories, large nodes, orphan memories."""
    from app.storage.memory import read_only_memories
    stale = find_stale_memories(store)
    nodes = store.list_mindmap_nodes()
    memories = read_only_memories(store, status="active")

    # Find oversized nodes (close to or exceeding threshold)
    large_nodes = [
        {"id": n.id, "handle": n.handle, "memory_count": len(n.memory_refs)}
        for n in nodes
        if len(n.memory_refs) >= CELL_DIVISION_THRESHOLD - 2
    ]

    # Find orphan memories (not referenced by any mind-map node)
    all_refs: Set[str] = set()
    for n in nodes:
        all_refs.update(n.memory_refs)
    orphans = [
        {"id": m.id, "content": m.content[:100], "tags": m.tags}
        for m in memories
        if m.id not in all_refs
    ]

    return {
        "stale_memories": stale,
        "stale_count": len(stale),
        "large_nodes": large_nodes,
        "orphan_memories": orphans,
        "orphan_count": len(orphans),
        "total_memories": len(memories),
        "total_nodes": len(nodes),
    }
