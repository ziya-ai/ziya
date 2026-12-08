"""Join for chat_spawn(report=true) (app/utils/spawn_join.py).

A parent that asks for reports is resumed when every child is settled, with
a count of who reported.  What happens to a child that ends without
reporting is in tests/test_spawn_supervisor.py.  Children post in ``context``
mode, so no post starts a turn and chat_post's depth guard is not involved;
reports climb one level per join.

Real records under a temp ZIYA_HOME, the real relay and the real server
turn; only the model stream is replaced.
"""
import pytest

import app.agents.chat_turn_relay as relay
from app.utils import chat_post as cp
from app.utils import chat_spawn as sp
from app.utils import server_turn as st
from app.utils import spawn_join as sj

from tests.test_chat_spawn import ITEMS, _ask, spawn, starter  # noqa: F401
from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, env, factory, resolve, text, wait_done,
)


@pytest.fixture(autouse=True)
def _clean():
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


async def _spawn_reporting(parent, items=ITEMS):
    _ask(parent)
    out = await spawn(parent, items, report=True, watch_join=False)
    ids = [c["conversationId"] for c in out["children"]]
    for cid in ids:
        await wait_done(cid)
    return out, ids


def _wake_with(seen):
    """The real wake, with the model stream replaced."""
    async def wake(join, notice, final):
        mid = sj._write_notice(join.parent_id, notice)
        await st.start_server_turn(
            join.parent_id, {"kind": "spawn_join", "final": final, "messageId": mid},
            stream_factory=factory([text("combined answer"), DONE], seen),
            resolve_model=resolve, research_mode=join.mode)
    return wake


# ── report=false is chat_spawn as it was ──────────────────────────────────

async def test_without_report_nothing_is_registered_and_nothing_is_added(env):
    _src, parent = env
    _ask(parent)
    out = await spawn(parent, ITEMS)
    assert not sj.pending(parent)
    for c, item in zip(out["children"], ITEMS):
        await wait_done(c["conversationId"])
        humans = [m["content"] for m in _disk(B, c["conversationId"])["messages"]
                  if m["role"] == "human"]
        assert humans[-1] == item["instruction"]
    assert "resumed" not in out["message"]


# ── report=true ───────────────────────────────────────────────────────────

async def test_each_child_is_told_how_to_report_and_the_join_is_pending(env):
    _src, parent = env
    out, ids = await _spawn_reporting(parent)
    assert sj.pending(parent)
    assert "resumed here when all of them have finished" in out["message"]
    for cid, item in zip(ids, ITEMS):
        human = [m["content"] for m in _disk(B, cid)["messages"] if m["role"] == "human"][-1]
        assert human.startswith(item["instruction"])
        assert 'chat_post(chat_id="parent", mode="context")' in human
        assert f"ziya://chat/{parent}" in human


async def test_last_child_finishing_resumes_the_parent_with_the_count(env):
    _src, parent = env
    _out, (one, two) = await _spawn_reporting(parent)

    # One child reports, addressed as "parent"; the other ended without.
    posted = await cp.post_to_chat(one, "parent", "direction one: found X", "context")
    assert posted["target"]["conversationId"] == parent
    assert posted["join"] == {"reported": 1, "total": 2}
    assert posted["delivery"] == "appended" and "as your report (1 of 2" in posted["message"]
    assert relay.status(parent) is None or not relay.status(parent)["active"]   # context: no turn

    # The one that has not reported holds the join; it is reminded instead.
    poked = []

    async def poke(cid, cause, text, mode):
        poked.append((cid, cause))
    seen = {}
    assert await sj.tick(wake=_wake_with(seen), poke=poke) == []
    assert poked == [(two, "unreported")] and sj.pending(parent)
    await cp.post_to_chat(two, "parent", "direction two: found Y", "context")

    assert await sj.tick(wake=_wake_with(seen), poke=poke) == [parent]
    await wait_done(parent)
    assert not sj.pending(parent) and len(poked) == 1

    msgs = _disk(B, parent)["messages"]
    notice = next(m for m in msgs if m.get("spawnJoin"))
    assert notice["role"] == "peer" and notice["peerPost"]["mode"] == "context"
    assert "all 2 have finished; 2 of 2 reported" in notice["content"]
    assert "Direction one\u201d" in notice["content"] and "finished; reported" in notice["content"]
    assert msgs[-1]["role"] == "assistant" and "combined answer" in msgs[-1]["content"]
    # What the resumed turn was asked: the report and the notice, as history.
    question = seen["body"]["question"]
    assert "direction one: found X" in question and "all 2 have finished" in question
    # A second tick does nothing.
    assert await sj.tick(wake=_wake_with({})) == []


async def test_the_real_wake_is_the_default_and_starts_a_server_turn(env, monkeypatch):
    _src, parent = env
    _out, ids = await _spawn_reporting(parent)
    for cid in ids:
        sj.note_report(cid, parent)
    started = {}

    async def fake_start(cid, trigger=None, **kw):
        started.update(cid=cid, trigger=trigger, kw=kw)
        return "turn-x"
    monkeypatch.setattr(st, "start_server_turn", fake_start)
    assert await sj.tick() == [parent]
    assert started["cid"] == parent and started["trigger"]["kind"] == "spawn_join"
    assert started["trigger"]["final"] is True and "research_mode" in started["kw"]
    assert any(m.get("spawnJoin") for m in _disk(B, parent)["messages"])


async def test_a_running_child_holds_the_join_and_a_running_parent_is_not_interrupted(env):
    """A running child holds the join until it has reported.  Once it has,
    its still-running turn does not (tests/test_spawn_supervisor_after_report.py)."""
    _src, parent = env
    _out, (one, two) = await _spawn_reporting(parent)
    sj.note_report(one, parent)
    calls = []

    async def wake(join, notice, final):
        calls.append((join.parent_id, final))

    assert await sj.tick(active_ids=lambda: [two], wake=wake) == []          # child running
    sj.note_report(two, parent)
    assert await sj.tick(active_ids=lambda: [parent], wake=wake) == []       # parent busy
    assert sj.pending(parent) and calls == []
    assert await sj.tick(active_ids=lambda: [], wake=wake) == [parent]       # control
    assert calls == [(parent, True)]


async def test_reports_climb_two_levels_without_a_submit_post(env):
    """parent -> child -> grandchild.  The child ends its first turn waiting
    on the grandchild, so the parent's join must not count it as finished."""
    _src, parent = env
    _out, (child, other) = await _spawn_reporting(parent)
    sj.note_report(other, parent)
    out2 = await spawn(child, [{"title": "Deeper", "instruction": "dig"}],
                       report=True, watch_join=False)
    grand = out2["children"][0]["conversationId"]
    await wait_done(grand)
    assert sj._joins[parent].children[child].reported is False
    assert sj.states(sj._joins[parent], set())[child] == "waiting"

    # Grandchild reports in context mode: no turn, no depth guard.
    await cp.post_to_chat(grand, "parent", "deep finding", "context")
    woken = await sj.tick(wake=_wake_with({}))
    assert woken == [child]                      # the parent is still waiting on the child
    await wait_done(child)
    assert sj.pending(parent) and not sj.pending(child)

    # The resumed child reports upward, from a turn nobody 'submitted'.
    assert cp.is_peer_driven(child) is False
    up = await cp.post_to_chat(child, "parent", "child summary incl. deep finding", "context")
    assert up["join"] == {"reported": 2, "total": 2}
    assert await sj.tick(wake=_wake_with({})) == [parent]
    await wait_done(parent)
    notice = next(m for m in _disk(B, parent)["messages"] if m.get("spawnJoin"))
    assert "all 2 have finished; 2 of 2 reported" in notice["content"]


# ── pieces ────────────────────────────────────────────────────────────────

async def test_parent_as_a_target_needs_a_spawned_conversation(env):
    src, _dst = env
    with pytest.raises(cp.ChatPostError) as e:
        await cp.post_to_chat(src, "parent", "x", "context")
    assert "was not started that way" in str(e.value)


async def test_a_post_that_is_not_a_childs_report_is_not_counted(env):
    src, parent = env
    await _spawn_reporting(parent)
    out = await cp.post_to_chat(src, parent, "unrelated", "context")
    assert "join" not in out and "No turn was started" in out["message"]


async def test_the_resumed_turn_runs_at_the_spawning_turns_research_mode(env):
    from app.utils.research_mode import resolve as resolve_mode
    _src, parent = env
    sj.note_turn_mode(parent, resolve_mode({"rigor": "exhaustive", "evidence": "cited"}))
    _out, ids = await _spawn_reporting(parent)
    for cid in ids:
        sj.note_report(cid, parent)
    seen = {}
    await sj.tick(wake=_wake_with(seen))
    await wait_done(parent)
    mode = seen["body"]["config"]["researchMode"]
    assert (mode["rigor"], mode["evidence"]) == ("exhaustive", "cited")
    # Control: with no noted mode the resumed turn is at the defaults.
    sj.note_turn_mode(parent, None)
    assert sj.turn_mode(parent) is None


def test_the_spawn_tool_and_stream_chunks_are_wired():
    import inspect
    from pathlib import Path
    from app.mcp.tools.chat_spawn_tool import ChatSpawnInput, ChatSpawnTool
    assert "report" in ChatSpawnInput.model_fields
    assert 'report=bool(kwargs.get("report"))' in inspect.getsource(ChatSpawnTool.execute)
    d = " ".join(ChatSpawnTool.description.split())
    assert "report=true" in d and "resumed" in d and "mode 'submit'" not in d
    server = (Path(__file__).resolve().parents[1] / "app" / "server.py").read_text()
    assert "note_turn_mode(conversation_id, research_mode)" in server


# ── research context on the children ──────────────────────────────────────

async def _spawn_at(parent, rigor, **kw):
    from app.utils.research_mode import resolve as resolve_mode
    sj.note_turn_mode(parent, resolve_mode({"rigor": rigor}) if rigor else None)
    _ask(parent)
    out = await spawn(parent, ITEMS[:1], watch_join=False, **kw)
    cid = out["children"][0]["conversationId"]
    await wait_done(cid)
    return cid


async def test_a_deep_turns_reporting_child_is_marked_and_cannot_spawn(env):
    _src, parent = env
    child = await _spawn_at(parent, "deep", report=True)
    assert _disk(B, child)["researchContext"] == {"parentRigor": "deep", "levelsLeft": 0}
    n = len(sp_files())
    with pytest.raises(sp.ChatSpawnError) as e:
        await spawn(child, ITEMS[:1], report=True, watch_join=False)
    assert "one avenue of a deep investigation" in str(e.value) and len(sp_files()) == n


async def test_deep_levels_are_counted_down_and_the_guard_holds_at_the_last(env):
    # 2026-12-07: levels are a setting.  At 2, a deep child may spawn once more.
    from app.utils.research_mode import resolve as resolve_mode
    _src, parent = env
    sj.note_turn_mode(parent, resolve_mode({"rigor": "deep", "levels": 2, "perRound": 4}))
    _ask(parent)
    out = await spawn(parent, ITEMS[:1], report=True, watch_join=False)
    child = out["children"][0]["conversationId"]
    await wait_done(child)
    assert _disk(B, child)["researchContext"] == {
        "parentRigor": "deep", "perRound": "4", "levelsLeft": 1}
    sj.note_turn_mode(child, None)
    # Without report the grandchild is no avenue, and still carries the count.
    out = await spawn(child, ITEMS[:1], watch_join=False)
    plain = out["children"][0]["conversationId"]
    await wait_done(plain)
    assert _disk(B, plain)["researchContext"] == {"levelsLeft": 0}
    out = await spawn(child, ITEMS[:1], report=True, watch_join=False)        # control: allowed
    grand = out["children"][0]["conversationId"]
    await wait_done(grand)
    assert _disk(B, grand)["researchContext"] == {
        "parentRigor": "deep", "perRound": "4", "levelsLeft": 0}
    n = len(sp_files())
    for last in (grand, plain):
        with pytest.raises(sp.ChatSpawnError) as e:
            await spawn(last, ITEMS[:1], report=True, watch_join=False)
        assert "levels of child conversations it allows are used" in str(e.value)
    assert len(sp_files()) == n


async def test_the_childs_server_turn_runs_at_the_child_mode(env):
    _src, parent = env
    seen = {}
    start = lambda cid, trig: st.start_server_turn(                  # noqa: E731
        cid, trig, stream_factory=factory([text("on it"), DONE], seen), resolve_model=resolve)
    await _spawn_at(parent, "deep", report=True, start_turn=start)
    mode = seen["body"]["config"]["researchMode"]
    assert (mode["rigor"], mode["childOf"]) == ("standard", "deep")


async def test_no_context_without_report_or_below_deep(env):
    _src, parent = env
    assert "researchContext" not in _disk(B, await _spawn_at(parent, "deep"))
    assert "researchContext" not in _disk(B, await _spawn_at(parent, None, report=True))


async def test_exhaustive_children_inherit_it_may_spawn_and_get_the_raised_depth(env, monkeypatch):
    _src, parent = env
    child = await _spawn_at(parent, "exhaustive", report=True)
    assert _disk(B, child)["researchContext"] == {"parentRigor": "exhaustive", "levelsLeft": 4}
    # The child's own turn mode is not noted (its turn was server-started in
    # this test); its record says it is exhaustive, and that is enough.
    sj.note_turn_mode(child, None)
    out = await spawn(child, ITEMS[:1], report=True, watch_join=False)
    grand = out["children"][0]["conversationId"]
    await wait_done(grand)
    assert _disk(B, grand)["researchContext"] == {"parentRigor": "exhaustive", "levelsLeft": 3}
    # Depth: refused at the ordinary cap without the context, allowed with it.
    monkeypatch.setattr(sp, "MAX_DEPTH", 2)
    with pytest.raises(sp.ChatSpawnError):
        await spawn(grand, ITEMS[:1], watch_join=False)                    # not reporting
    assert (await spawn(grand, ITEMS[:1], report=True, watch_join=False))["success"]


def sp_files():
    from app.utils.paths import get_project_dir
    return sorted(p.name for p in (get_project_dir(B) / "chats").glob("*.json")
                  if not p.name.startswith("_"))
