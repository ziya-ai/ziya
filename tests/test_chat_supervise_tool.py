"""chat_supervise (app/mcp/tools/chat_supervise_tool.py): the tool reaches
the spawn supervisor's adopt and status, and is registered."""
import pytest

from app.utils import chat_post as cp
from app.utils import chat_spawn as sp
from app.utils import spawn_join as sj
from app.utils import spawn_supervisor as sup

from tests.test_chat_spawn import ITEMS, _ask, spawn
from tests.test_server_turn import env, wait_done  # noqa: F401 -- env is a fixture


@pytest.fixture(autouse=True)
def _clean():
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


def test_it_is_registered_beside_chat_spawn():
    from app.mcp.builtin_tools import get_conversation_organize_tools
    names = {t.name for t in get_conversation_organize_tools()}
    assert {"chat_spawn", "chat_supervise"} <= names


async def test_adopt_then_status_through_the_tool(env, monkeypatch):
    from app.mcp.tools.chat_supervise_tool import ChatSuperviseTool
    _src, parent = env
    _ask(parent)
    out = await spawn(parent, ITEMS)                       # report=false: unsupervised
    one, two = [c["conversationId"] for c in out["children"]]
    for cid in (one, two):
        await wait_done(cid)
    await cp.post_to_chat(one, parent, "findings", "context")

    async def fake_pass(**kw):
        return {}
    monkeypatch.setattr(sup, "run_pass", fake_pass)        # no model turns in this test
    tool = ChatSuperviseTool()
    assert (await tool.execute(action="status"))["trees"] == []

    res = await tool.execute(action="adopt", chat_id=two)
    assert res["adopted"] is True and res["root"] == parent
    assert (res["children"], res["reported"]) == (2, 1)
    assert sj.pending(parent)

    trees = (await tool.execute(action="status", chat_id=one))["trees"]
    assert [t["root"] for t in trees] == [parent]
    states = {c["id"]: c["state"] for c in trees[0]["joins"][0]["children"]}
    assert states == {one: "reported", two: "silent"}

    assert (await tool.execute(action="adopt", chat_id=parent))["adopted"] is False
    bad = await tool.execute(action="adopt", chat_id=_src)
    assert bad["error"] is True and "no spawned children" in bad["message"]
    assert (await tool.execute(action="nope"))["error"] is True


async def test_replace_through_the_tool(env):
    """The manual form of what following a handoff does: a conversation
    names its replacement, or the replacement names what it takes over
    ('current' is the caller)."""
    from app.context import set_conversation_id
    from app.mcp.tools.chat_supervise_tool import ChatSuperviseInput, ChatSuperviseTool
    from app.models.chat import ChatCreate
    from app.storage.chats import ChatStorage
    from app.utils.paths import get_project_dir
    from tests.test_server_turn import B
    assert "replacement_id" in ChatSuperviseInput.model_fields
    _src, parent = env
    _ask(parent)
    out = await spawn(parent, ITEMS, report=True, watch_join=False)
    one, two = [c["conversationId"] for c in out["children"]]
    for cid in (one, two):
        await wait_done(cid)
    make = lambda t: ChatStorage(get_project_dir(B)).create(ChatCreate(title=t)).id  # noqa: E731
    first, second = make("First"), make("Second")
    tool = ChatSuperviseTool()

    set_conversation_id(one)                               # the failing one hands on
    res = await tool.execute(action="replace", replacement_id=first)
    assert res["by"] == first and list(sj._joins[parent].children) == [first, two]

    set_conversation_id(second)                            # a stand-in takes over
    res = await tool.execute(action="replace", chat_id=two, replacement_id="current")
    assert res["by"] == second and list(sj._joins[parent].children) == [first, second]

    bad = await tool.execute(action="replace", chat_id=two)
    assert bad["error"] is True and "replacement_id" in bad["message"]
    bad = await tool.execute(action="replace", chat_id=one, replacement_id=second)
    assert bad["error"] is True
    assert (await tool.execute(action="nope"))["error"] is True
