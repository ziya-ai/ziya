"""A comparator UPDATE across layers is refused in code.

Live 2026-11-15/16: the same-claim comparator prompt forbids cross-layer
merges, yet two UPDATEs replaced a domain_context memory with a decision and
lost the facts the old text held.  ``_update_refusal`` enforces the rule;
these run the real extraction entry point with the comparator answering
UPDATE and check what the stores show afterwards.  The same-layer case is
the positive control that the UPDATE path ran at all.
"""
import json
from unittest.mock import patch

import pytest

from app.memory.extractor import (UPDATE_LOG_FILENAME, _update_refusal,
                                  run_post_conversation_extraction)
from app.models.memory import Memory

OLD = "FCTS = Forward Channel Transport System"
NEW = "FCTS abbreviates Forward Channel Transport System (restated)"


def test_refusal_reason():
    assert _update_refusal(Memory(content="x", layer="domain_context"), "decision") \
        == "cross-layer domain_context->decision"
    assert _update_refusal(Memory(content="x", layer="decision"), "decision") is None


async def _run(tmp_path, existing_layer):
    from app.storage.memory import MemoryStorage
    from app.storage.proposals import ProposalsStore
    store = MemoryStorage(memory_dir=tmp_path / "memory")
    proposals = ProposalsStore(memory_dir=tmp_path / "memory")
    existing = store.save(Memory(content=OLD, layer=existing_layer, tags=["fcts", "transport"],
                                 learned_from_conversation="conv-origin"))
    messages = [{"role": "user",
                 "content": f"FCTS abbreviates Forward Channel Transport System "
                            f"(restating in turn {i}) with sufficient length to pass "
                            f"the stripping length gate."} for i in range(4)]

    async def mock_call(category, system_prompt, user_message, max_tokens=2048, temperature=0.2):
        if category == "memory_comparison":
            return json.dumps({"action": "UPDATE", "target_id": existing.id})
        return json.dumps([{"content": NEW, "layer": "lexicon", "tags": ["fcts"],
                            "confidence": "high"}])

    with patch("app.mcp.builtin_tools.is_builtin_category_enabled", return_value=True), \
         patch("app.storage.memory.get_memory_storage", return_value=store), \
         patch("app.storage.proposals.get_proposals_store", return_value=proposals), \
         patch("app.services.model_resolver.call_service_model", side_effect=mock_call), \
         patch("app.memory.extraction_cursor.load_extracted_windows", return_value=set()):
        result = await run_post_conversation_extraction(messages, "conv-a")
    return store, proposals, existing, result, tmp_path / "memory" / UPDATE_LOG_FILENAME


@pytest.mark.asyncio
async def test_same_layer_update_is_applied(tmp_path):
    store, proposals, existing, result, log = await _run(tmp_path, "lexicon")
    assert store.get(existing.id).content == NEW
    assert result["saved"] == 1 and log.exists()


@pytest.mark.asyncio
async def test_cross_layer_update_is_refused_and_candidate_kept(tmp_path):
    store, proposals, existing, result, log = await _run(tmp_path, "architecture")
    kept = store.get(existing.id)
    assert kept.content == OLD and kept.layer == "architecture"
    assert kept.corroborations == 0 and not kept.relations.get("supersedes")
    assert [m for m in store.list_memories() if m.status == "archived"] == []
    assert not log.exists()
    # The candidate is not dropped: it becomes a probationary proposal.
    assert result["saved"] == 0 and result["proposed"] == 1
    assert [p["content"] for p in proposals.list_open()] == [NEW]
