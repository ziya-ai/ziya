"""A continuation committed from the handoff drawer keeps its source's tool
placements (app/api/handoff.py ``commit_handoff``).

Reported 2026-12-04: conversation 7d0c51c2 had Slack moved within reach; its
drawer continuation 49a7a385 was sent Slack's 74 tools again.  The automatic
handoff (chat_spawn.build_handoff_child) copied ``placements`` and
``loadedMcp``; the drawer's commit did not.

Seam: tools are moved for the source the way overflow recovery moves them ->
the drawer commit -> the request filter the executor builds the child's tool
list with.  Storage and the bench are real (the ``world`` fixture).
"""
from app.utils import overflow_tool_move as otm
from app.utils.overflow_tool_move import Move

from tests.test_overflow_tool_move import ALL_TOOLS, PAYLOAD, withheld, world  # noqa: F401


def test_a_drawer_handoff_keeps_the_tools_its_source_moved_within_reach(world, monkeypatch):
    monkeypatch.setattr("app.utils.spawn_supervisor.on_handoff_committed", lambda *a: None)
    moved = otm.apply(world.root, world.a, [
        Move("jira", ("search_issues",), ("create_issue", "list_boards"), 1),
        Move("slack", (), ("list_channels", "post_message"), 1)])
    assert len(moved) == 2
    expected = ["create_issue", "list_boards", "list_channels", "post_message"]
    assert withheld(world, world.a) == expected

    from app.api import handoff
    out = handoff.commit_handoff(world.pid, world.a, handoff.CommitBody(document="Carry on."))
    child = out["child"]["id"]
    assert out["child"]["placements"] == {"mcp:jira": "ondemand", "mcp:slack": "ondemand"}
    # The tool called in the source stays loaded in the continuation.
    assert withheld(world, child) == expected
    assert withheld(world, world.b) == []                        # control: untouched
    # A later change in the source does not reach the continuation.
    otm.apply(world.root, world.a, [Move("jira", (), ("search_issues",), 1)])
    assert withheld(world, child) == expected


def test_both_handoff_paths_carry_the_same_settings():
    import inspect
    from app.api import handoff
    from app.utils import chat_spawn
    assert {"placements", "loadedMcp", "activeAgent", "researchPreference",
            "modelPreference"} <= set(chat_spawn.INHERITED_PREFERENCES)
    assert "INHERITED_PREFERENCES" in inspect.getsource(handoff.commit_handoff)
    assert "INHERITED_PREFERENCES" in inspect.getsource(chat_spawn.build_handoff_child)
