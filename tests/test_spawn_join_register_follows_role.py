"""A join is registered where its reports are counted.

2026-12-08: a conversation whose role had moved (automatic handoff, replace)
spawned reporting children.  ``register`` kept the join under the spawning
conversation; ``note_report`` counted each report for the conversation that
holds the role, which had no join.  No report was ever counted.
"""
import pytest

from app.utils import spawn_join as sj


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    sj._reset_for_tests()
    monkeypatch.setattr(sj, "_default_active", lambda: [])
    yield
    sj._reset_for_tests()


KIDS = [{"conversationId": "kid1", "title": "k1"}, {"conversationId": "kid2", "title": "k2"}]


def test_children_spawned_after_the_role_moved_are_counted():
    sj.transfer("OLD", "NEW")
    sj.register("OLD", KIDS, watch=False)
    assert list(sj._joins) == ["NEW"]
    assert sj.wait_status("NEW")["remaining"] == 2
    # However the report is addressed, it is counted once for the holder.
    assert sj.note_report("kid1", "OLD") == {"reported": 1, "total": 2}
    assert sj.note_report("kid2", "NEW") == {"reported": 2, "total": 2}
    assert sj.wait_status("NEW")["remaining"] == 0
    assert sj.root_of("kid1") == "NEW"


def test_a_second_spawn_adds_to_the_holders_join():
    sj.register("NEW", KIDS[:1], watch=False)
    sj.transfer("OLD", "NEW")
    sj.register("OLD", KIDS[1:], watch=False)
    assert list(sj._joins) == ["NEW"]
    assert list(sj._joins["NEW"].children) == ["kid1", "kid2"]


def test_the_join_keeps_the_mode_of_the_turn_that_spawned():
    sj.transfer("OLD", "NEW")
    sj._turn_modes["OLD"] = {"rigor": "deep"}
    sj.register("OLD", KIDS, watch=False)
    assert sj._joins["NEW"].mode == {"rigor": "deep"}


def test_a_conversation_whose_role_has_not_moved_is_unchanged():
    sj.register("P", KIDS, watch=False)
    assert list(sj._joins) == ["P"]
    assert sj.note_report("kid1", "P") == {"reported": 1, "total": 2}
