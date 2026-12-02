"""A handoff-style spawned child keeps the parent's conversation-level
capability state, as a fork-style child does.

A fork copies the whole record.  A handoff-style child (used when the parent
is large) is built from scratch and dropped ``placements``, ``loadedMcp`` and
``activeAgent``, so a skill forced on or off in a large parent reverted to
the project default in its children.
"""
import copy

from app.models.chat import Chat
from app.utils import chat_spawn

ITEM = {"title": "t", "instruction": "look at X"}
STATE = {
    "placements": {"skill:code_review": "always", "mcp:quip_mcp": "off"},
    "loadedMcp": {"grafana_mcp": "*"},
    "activeAgent": "reviewer",
}


def _parent(**extra):
    return {"id": "par", "title": "p", "messages": [], "createdAt": 1, "lastActiveAt": 1, **extra}


def test_handoff_child_carries_what_a_fork_child_carries():
    parent = _parent(**copy.deepcopy(STATE))
    fork = chat_spawn.build_fork_child(copy.deepcopy(parent), "p", dict(ITEM), [], 2)
    hand = chat_spawn.build_handoff_child(copy.deepcopy(parent), "p", dict(ITEM), [], "doc", 2)
    for field, value in STATE.items():
        assert fork[field] == value, field          # control: the fork always had it
        assert hand[field] == value, field
    # A copy, not the parent's object.
    assert hand["placements"] is not parent["placements"]


def test_the_field_is_the_one_the_bench_reads_from_the_record():
    """services/bench._conversation_placements reads Chat.placements."""
    hand = chat_spawn.build_handoff_child(_parent(**copy.deepcopy(STATE)), "p", dict(ITEM), [], "doc", 2)
    chat = Chat(**hand)
    assert chat.placements == STATE["placements"]
    assert chat.loadedMcp == STATE["loadedMcp"]
    assert chat.activeAgent == "reviewer"
    import inspect
    from app.services import bench
    assert 'getattr(chat, "placements", None)' in inspect.getsource(bench._conversation_placements)


def test_a_parent_without_them_adds_nothing():
    hand = chat_spawn.build_handoff_child(_parent(), "p", dict(ITEM), [], "doc", 2)
    for field in STATE:
        assert field not in hand
