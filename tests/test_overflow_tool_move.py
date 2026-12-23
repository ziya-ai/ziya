"""Moving never-called MCP tools within reach on a refused request
(app/utils/overflow_tool_move.py, design/context-overflow-recovery.md
decision 3).

Seams: the saved record and the live message list say which tools were
called -> plan -> the conversation layer is written -> the request filter
(mcp_filter_for_root, what the executor builds its tool list with) withholds
the moved tools and keeps the called ones -> a second conversation and the
project layer are untouched.  Storage and the bench are real; only the MCP
manager is a stand-in.
"""
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.utils import bench_prompt as bp
from app.utils import handoff_prelude as hp
from app.utils import mcp_ondemand as od
from app.utils import overflow_resend as orr
from app.utils import overflow_tool_move as otm
from app.utils import tool_history_rewrite as thr
from app.utils.overflow_tool_move import Move, plan

F4 = "`" * 4


def _tool(name, server, pad=4000):
    return SimpleNamespace(name=name, description="d" * pad,
                           metadata={"server_name": server} if server else {},
                           inputSchema={"type": "object"})


JIRA = ["search_issues", "create_issue", "list_boards"]
SLACK = ["post_message", "list_channels"]
ALL_TOOLS = ([_tool(n, "jira", 6000) for n in JIRA] + [_tool(n, "slack", 3000) for n in SLACK]
             + [_tool("file_read", None)])
PAYLOAD = [{"name": ("mcp_" if t.metadata else "") + t.name, "description": t.description,
            "input_schema": {"type": "object"}} for t in ALL_TOOLS]


def _mgr():
    def client(names):
        return SimpleNamespace(is_connected=True, tools=[
            SimpleNamespace(name=n, description="x", inputSchema={}) for n in names])
    return SimpleNamespace(clients={"jira": client(JIRA), "slack": client(SLACK)},
                           server_configs={"jira": {}, "slack": {}},
                           _quarantined_servers=set(), is_initialized=True)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A project with two conversations; the first has called one Jira tool."""
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path))
    monkeypatch.delenv("ZIYA_OVERFLOW_TOOL_MOVE", raising=False)
    od._sticky.clear()
    orr._reset_for_tests()
    hp.clear_pressure_cache()
    thr.clear_fold_savings()
    from app.models.chat import ChatCreate, ChatUpdate, Message
    from app.models.project import ProjectCreate
    from app.storage.projects import ProjectStorage
    from app.utils.paths import get_ziya_home
    repo = tmp_path / "repo"
    repo.mkdir()
    proj = ProjectStorage(get_ziya_home()).create(ProjectCreate(path=str(repo), name="repo"))
    store = od._chat_storage(proj.id)
    a, b = store.create(ChatCreate(title="a")), store.create(ChatCreate(title="b"))
    called = (f"Looking.\n\n{F4}tool:mcp_search_issues|Jira: search|json\n"
              f"{{\"issues\": []}}\n{F4}\n\nNone found.")
    store.update(a.id, ChatUpdate(messages=[
        Message(id="m1", role="assistant", content=called, timestamp=1)]))
    with patch("app.mcp.manager.get_mcp_manager", return_value=_mgr()):
        yield SimpleNamespace(root=str(repo), pid=proj.id, a=a.id, b=b.id, store=store)
    od._sticky.clear()
    orr._reset_for_tests()
    hp.clear_pressure_cache()


def withheld(world, cid):
    """Names the request filter drops for ``cid``."""
    f = bp.mcp_filter_for_root(world.root, cid, tools=ALL_TOOLS)
    return sorted(t.name for t in ALL_TOOLS
                  if not f.allows(bp._tool_server(t), t.name))


# ── plan (pure) ───────────────────────────────────────────────────────────

TRIPLES = [("jira", n, 100) for n in JIRA] + [("slack", n, 300) for n in SLACK] + [(None, "file_read", 900)]
ON_HAND = {"jira": "always", "slack": "always"}


def test_plan_keeps_called_tools_and_never_touches_builtins():
    moves = plan(TRIPLES, {"mcp_search_issues", "file_read"}, ON_HAND, {})
    assert moves == [Move("slack", (), ("list_channels", "post_message"), 600),
                     Move("jira", ("search_issues",), ("create_issue", "list_boards"), 200)]
    # Every tool of a server was called: nothing to move.
    assert plan(TRIPLES, set(JIRA) | set(SLACK), ON_HAND, {}) == []


def test_plan_skips_servers_not_on_hand_or_already_loaded_whole():
    assert [m.server for m in plan(TRIPLES, set(), {"jira": "ondemand", "slack": "off"}, {})] == []
    assert [m.server for m in plan(TRIPLES, set(), ON_HAND, {"slack": od.ALL})] == ["jira"]
    # Native tool search defers a within-reach server whole, called tools
    # included, so a server with a called tool stays on hand there.
    assert [m.server for m in plan(TRIPLES, {"search_issues"}, ON_HAND, {}, native=True)] == ["slack"]


def test_live_calls_are_read_from_each_provider_format_and_from_replayed_results():
    conv = [
        {"role": "assistant", "content": 'x\n‹tool_result trust="low" tool="mcp_list_boards" label="b"›\nr\n‹/tool_result›'},
        {"role": "assistant", "content": [{"type": "tool_use", "id": "1", "name": "mcp_post_message", "input": {}}]},
        {"role": "assistant", "content": [{"toolUse": {"toolUseId": "2", "name": "create_issue"}}]},
        {"role": "assistant", "content": None, "tool_calls": [{"function": {"name": "mcp_list_channels"}}]},
        {"role": "user", "content": "I never called mcp_search_issues"},
    ]
    assert otm.live_tool_calls(conv) == {"list_boards", "post_message", "create_issue", "list_channels"}


# ── the conversation layer ────────────────────────────────────────────────

def test_the_move_is_written_for_this_conversation_only_and_called_tools_stay(world):
    assert withheld(world, world.a) == []                                  # control
    moves = otm.plan_for(world.root, world.a, [], ALL_TOOLS, PAYLOAD)
    assert {m.server: m.keep for m in moves} == {"jira": ("search_issues",), "slack": ()}
    assert {m.server for m in otm.apply(world.root, world.a, moves)} == {"jira", "slack"}
    assert withheld(world, world.a) == ["create_issue", "list_boards", "list_channels", "post_message"]
    # The other conversation and the project layer still have everything.
    assert withheld(world, world.b) == []
    from app.services import bench
    layers = bench.load_layers(world.pid, world.a)
    assert layers["conversation"] == {"mcp:jira": "ondemand", "mcp:slack": "ondemand"}
    assert not layers["project"] and not layers["user"]
    assert od.read_record(world.pid, world.a) == {"jira": ["search_issues"]}
    # A second refusal finds nothing left to move.
    assert otm.plan_for(world.root, world.a, [], ALL_TOOLS, PAYLOAD) == []


def test_a_spawned_child_inherits_the_move(world):
    otm.apply(world.root, world.a, otm.plan_for(world.root, world.a, [], ALL_TOOLS, PAYLOAD))
    from app.utils import chat_spawn
    src = world.store._read_json(world.store._chat_file(world.a))
    child = chat_spawn.build_handoff_child(
        src, world.pid, {"title": "c", "instruction": "go", "files": [], "model": None},
        [], "## State\nx", 1)
    assert child["placements"] == {"mcp:jira": "ondemand", "mcp:slack": "ondemand"}
    assert child["loadedMcp"] == {"jira": ["search_issues"]}


def test_an_unreadable_history_or_the_switch_moves_nothing(world, monkeypatch):
    assert otm.plan_for(world.root, "no-such-chat", [], ALL_TOOLS, PAYLOAD) == []
    monkeypatch.setenv("ZIYA_OVERFLOW_TOOL_MOVE", "0")
    assert otm.plan_for(world.root, world.a, [], ALL_TOOLS, PAYLOAD) == []


# ── through recover ───────────────────────────────────────────────────────

def _refused(world, **kw):
    orr.stash(world.a, [])
    conv = [{"role": "user", "content": "go"}]
    with patch.object(orr, "_chars_per_token", lambda t, c: 4.0):
        out = orr.recover(world.a, conv, 0, "prompt is too long: 1010 tokens > 1000 maximum",
                          server_turn=False, project_root=world.root, **kw)
    return out, conv


def test_recover_moves_tools_tells_the_model_and_asks_for_a_rebuild(world):
    out, conv = _refused(world, all_tools=ALL_TOOLS, tools=PAYLOAD)
    assert out["retool"] is True
    step, = out["steps"]
    assert step["kind"] == "tools_within_reach" and step["undoable"]
    # Only as much as the overshoot needs: the larger server alone is enough.
    assert [i["key"] for i in step["items"]] == ["mcp:jira"]
    assert step["items"][0]["kept"] == ["search_issues"]
    assert withheld(world, world.a) == ["create_issue", "list_boards"]
    told = conv[-1]["content"]
    assert "jira (2 tools)" in told and "load_server_tools" in told and "Nothing is disabled" in told
    assert "moved 2 unused tools from jira within reach for this conversation" in out["line"]


def test_recover_without_a_tool_list_or_when_not_allowed_moves_nothing(world):
    for kw in ({}, {"all_tools": ALL_TOOLS, "tools": PAYLOAD, "allow_tool_move": False}):
        out, conv = _refused(world, **kw)
        assert out is None and conv == [{"role": "user", "content": "go"}]
        assert withheld(world, world.a) == []
    out, _ = _refused(world, all_tools=ALL_TOOLS, tools=PAYLOAD)          # control
    assert out and out["retool"]


def test_the_executor_passes_its_tools_and_rebuilds_after_a_move():
    """Fails until the executor diff is applied."""
    import inspect
    from app.streaming_tool_executor import StreamingToolExecutor
    src = inspect.getsource(StreamingToolExecutor._stream_with_tools_impl)
    assert src.count("overflow_resend.recover_async(") == 2
    # Each recover() call passes the tool list (error_chunk passes it too,
    # so the string is scoped to the call, not counted in the file).
    for at in (i for i in range(len(src)) if src.startswith("overflow_resend.recover_async(", i)):
        assert "all_tools=all_tools, tools=bedrock_tools" in src[at:at + 500]
    assert src.count("allow_tool_move=not tool_allowlist") == 2
    assert src.count("_recovered.get('retool')") == 2
    for at in (i for i in range(len(src)) if src.startswith("_recovered.get('retool')", i)):
        assert "self._load_and_prepare_tools(" in src[at:at + 500]
