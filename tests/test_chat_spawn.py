"""chat_spawn (app/utils/chat_spawn.py, design/model-spawned-subthreads.md).

Real records under a temp ZIYA_HOME, the real relay and the real server
turn; only the model stream is replaced.  The requirement under test: a
spawned child is what a hand-made fork plus a sent instruction is.
"""
import asyncio
import json
from pathlib import Path

import pytest

import app.agents.chat_turn_relay as relay
from app.utils import chat_spawn as sp
from app.utils import server_turn as st
from app.utils.paths import get_project_dir

from tests.test_server_turn import (  # noqa: F401 -- env is a fixture
    B, DONE, _disk, _write, env, factory, resolve, text, wait_done, wait_for,
)

ROOT = Path(__file__).resolve().parents[1]
SMALL = lambda parent, model: (10, 1000)       # noqa: E731
LARGE = lambda parent, model: (900, 1000)      # noqa: E731
OK_MODEL = lambda model: None                  # noqa: E731


@pytest.fixture(autouse=True)
def _clean():
    sp._reset_for_tests()
    yield
    sp._reset_for_tests()


def starter(frames=None, **fkw):
    frames = frames or [text("on it"), DONE]
    return lambda cid, trig: st.start_server_turn(
        cid, trig, stream_factory=factory(frames, {}, **fkw), resolve_model=resolve)


def _chat_files():
    return sorted(p.name for p in (get_project_dir(B) / "chats").glob("*.json")
                  if not p.name.startswith("_"))


def _ask(parent):
    """The parent as it is when its model calls the tool: the request that
    led to the spawn is its last message, unanswered."""
    raw = _disk(B, parent)
    raw["messages"].append({"id": "h9", "role": "human", "content": "pursue both", "timestamp": 9})
    _write(B, parent, raw)
    return raw


async def spawn(parent, items, **kw):
    kw.setdefault("start_turn", starter())
    kw.setdefault("measure", SMALL)
    kw.setdefault("validate_model", OK_MODEL)
    return await sp.spawn_children(parent, items, **kw)


ITEMS = [{"title": "Direction one", "instruction": "Pursue direction one."},
         {"title": "Direction two", "instruction": "Pursue direction two."}]


# ── small parent: a fork ──────────────────────────────────────────────────

async def test_children_are_forks_with_the_instruction_sent(env):
    _src, parent = env
    before = _ask(parent)
    out = await spawn(parent, ITEMS)
    assert [c["kind"] for c in out["children"]] == ["fork", "fork"]
    for c, item in zip(out["children"], ITEMS):
        cid = c["conversationId"]
        await wait_done(cid)
        rec = await wait_for(lambda: (_disk(B, cid)["messages"][-1].get("turnStatus") == "complete")
                             and _disk(B, cid))
        assert (rec["lineageKind"], rec["branchedFrom"], rec["lineageRootId"]) == ("fork", parent, parent)
        assert rec[sp.SPAWNED_BY_FIELD] == parent and rec["title"] == item["title"]
        assert not rec.get("handedOffTo")
        # The copied transcript up to its last answered point, the
        # instruction as the user's message, then the answer.
        assert [(m["role"], m["content"]) for m in rec["messages"]] == [
            ("human", "first q"), ("assistant", "first a"), ("human", "muted q"),
            ("human", item["instruction"]), ("assistant", "on it")]
        assert rec["hasUnreadResponse"] is True
        assert c["link"].endswith(cid) and c["turnId"]
    assert _disk(B, parent) == before                       # the parent is not touched


async def test_all_turns_run_at_once(env):
    _src, parent = env
    gate = asyncio.Event()
    out = await spawn(parent, ITEMS, start_turn=starter([text("a"), text("b"), DONE],
                                                         gate=gate, gate_after=1))
    ids = {c["conversationId"] for c in out["children"]}
    running = {s["conversation_id"] for s in relay.active_statuses()}
    assert ids <= running and all(s["server_authored"] for s in relay.active_statuses())
    assert sp.running_for_root(parent) == 2
    gate.set()
    for cid in ids:
        await wait_done(cid)
    assert sp.running_for_root(parent) == 0


async def test_matches_a_hand_made_fork_plus_send(env):
    """Acceptance: same record as forking, typing the instruction, Enter."""
    from app.mcp.tools.conversation_organize_tools import ChatForkTool
    _src, parent = env
    item = ITEMS[0]
    forked = await ChatForkTool().execute(chat_id=parent, title=item["title"])
    hand = forked["conversation"]["conversationId"]
    raw = _disk(B, hand)
    raw["messages"].append({"id": "x", "role": "human", "content": item["instruction"], "timestamp": 5})
    _write(B, hand, raw)
    await starter()(hand, {"kind": "test"})
    await wait_done(hand)

    out = await spawn(parent, [item])
    made = out["children"][0]["conversationId"]
    await wait_done(made)

    def view(cid):
        rec = _disk(B, cid)
        if rec["messages"][-1].get("turnStatus") != "complete":
            return None
        keep = ("title", "lineageKind", "branchedFrom", "lineageRootId", "groupId", "folderId",
                "contextIds", "skillIds", "projectId", "hasUnreadResponse", "handedOffTo",
                "branchedAtMessageIndex", "isActive")
        return ({k: rec.get(k) for k in keep},
                [(m["role"], m["content"], bool(m.get("muted")), m.get("turnStatus"))
                 for m in rec["messages"]])
    assert await wait_for(lambda: view(made)) == await wait_for(lambda: view(hand))


# ── large parent: handoff-style ───────────────────────────────────────────

async def test_large_parent_gives_handoff_style_children_sharing_one_document(env):
    _src, parent = env
    out = await spawn(parent, ITEMS, measure=LARGE, handoff_document="## Objective\nShip it.")
    assert [c["kind"] for c in out["children"]] == ["handoff", "handoff"]
    for c, item in zip(out["children"], ITEMS):
        cid = c["conversationId"]
        await wait_done(cid)
        rec = await wait_for(lambda: len(_disk(B, cid)["messages"]) == 2 and _disk(B, cid))
        assert (rec["lineageKind"], rec["branchedFrom"]) == ("handoff", parent)
        assert rec["handoff"]["document"] == "## Objective\nShip it."
        assert [(m["role"], m["content"]) for m in rec["messages"]] == [
            ("human", item["instruction"]), ("assistant", "on it")]
    assert not _disk(B, parent).get("handedOffTo")           # the parent stays live


async def test_the_parents_own_draft_is_the_document_when_none_is_passed(env):
    _src, parent = env
    raw = _disk(B, parent)
    raw["handoffDraft"] = {"document": "draft text", "generatedAt": 1}
    _write(B, parent, raw)
    out = await spawn(parent, ITEMS[:1], measure=LARGE)
    assert _disk(B, out["children"][0]["conversationId"])["handoff"]["document"] == "draft text"


async def test_context_overrides_the_size_rule(env):
    _src, parent = env
    out = await spawn(parent, [{**ITEMS[0], "context": "full"},
                               {**ITEMS[1], "context": "handoff"}],
                      measure=LARGE, handoff_document="doc")
    assert [c["kind"] for c in out["children"]] == ["fork", "handoff"]


def test_the_size_rule():
    assert sp.choose_kind("auto", 400, 1000) == "fork"       # at the threshold: still a fork
    assert sp.choose_kind("auto", 401, 1000) == "handoff"
    assert sp.choose_kind("auto", 10**9, 0) == "fork"        # window unknown
    assert sp.choose_kind("full", 999, 1000) == "fork"
    assert sp.choose_kind("handoff", 1, 1000) == "handoff"


# ── files and model ───────────────────────────────────────────────────────

async def test_children_get_the_spawning_turns_files_and_a_named_model(env):
    _src, parent = env
    raw = _disk(B, parent)
    raw["additionalFiles"] = ["a.py"]
    _write(B, parent, raw)
    sp.note_turn_files(parent, ["b.py", "a.py"])
    out = await spawn(parent, [{**ITEMS[0], "model": "opus4.5"}, ITEMS[1]])
    one, two = (_disk(B, c["conversationId"]) for c in out["children"])
    assert one["additionalFiles"] == ["a.py", "b.py"] == two["additionalFiles"]
    assert one["modelPreference"] == "opus4.5" and not two.get("modelPreference")


# ── refusals create nothing ───────────────────────────────────────────────

@pytest.mark.parametrize("items, kw, needle", [
    ([], {}, "non-empty"),
    ([{"title": "t", "instruction": "i"}] * 17, {}, "limit is 16"),
    ([{"title": "", "instruction": "i"}], {}, "title"),
    ([{"title": "t", "instruction": "  "}], {}, "instruction"),
    ([{"title": "t", "instruction": "i", "context": "brief"}], {}, "context"),
    ([{"title": "t", "instruction": "i", "model": "nope"}],
     {"validate_model": lambda m: "unknown model"}, "unknown model"),
    ([{"title": "t", "instruction": "i"}], {"measure": LARGE}, "handoff_document"),
    # The running-turn cap is not a refusal: tests/test_spawn_queue.py.
])
async def test_a_refused_call_creates_nothing(env, items, kw, needle):
    _src, parent = env
    kw = dict(kw)
    before = _chat_files()
    started = []
    with pytest.raises(sp.ChatSpawnError, match=needle):
        await spawn(parent, items, start_turn=lambda c, t: started.append(c), **kw)
    assert _chat_files() == before and started == []


async def test_depth_is_capped_and_counts_spawned_levels_only(env):
    _src, parent = env
    cur = parent
    for level in range(sp.MAX_DEPTH):
        out = await spawn(cur, ITEMS[:1])
        cur = out["children"][0]["conversationId"]
        await wait_done(cur)
        await wait_for(lambda: _disk(B, cur)["messages"][-1].get("turnStatus") == "complete")
    before = _chat_files()
    with pytest.raises(sp.ChatSpawnError, match="levels deep"):
        await spawn(cur, ITEMS[:1])
    assert _chat_files() == before
    # A hand-made fork of that child is not a spawned level: it may spawn.
    from app.mcp.tools.conversation_organize_tools import ChatForkTool
    raw = _disk(B, cur)
    raw.pop(sp.SPAWNED_BY_FIELD)
    _write(B, cur, raw)
    assert (await spawn(cur, ITEMS[:1]))["children"]


async def test_a_turn_that_cannot_start_is_reported_and_the_child_kept(env):
    _src, parent = env

    def boom(cid, trig):
        raise RuntimeError("no model")
    out = await spawn(parent, ITEMS[:1], start_turn=boom)
    child = out["children"][0]
    assert child["turnError"] == "no model" and "turnId" not in child
    assert _disk(B, child["conversationId"])["messages"][-1]["content"] == ITEMS[0]["instruction"]
    assert sp.running_for_root(parent, []) == 0


def test_answered_prefix():
    h = lambda c, **k: {"role": "human", "content": c, **k}        # noqa: E731
    a = lambda c, **k: {"role": "assistant", "content": c, **k}    # noqa: E731
    assert sp.answered_prefix([h("q"), a("x"), h("spawn please")]) == [h("q"), a("x")]
    # A server-started parent turn's partial save goes too.
    assert sp.answered_prefix([h("q"), a("x"), h("go"), a("par", turnStatus="streaming")]) == [h("q"), a("x")]
    assert sp.answered_prefix([h("q"), a("x")]) == [h("q"), a("x")]
    assert sp.answered_prefix([h("q", muted=True)]) == [h("q", muted=True)]


# ── seams ─────────────────────────────────────────────────────────────────

def test_the_default_starter_is_the_server_turn():
    import inspect
    assert "start_server_turn(conversation_id, trigger)" in inspect.getsource(sp._default_start_turn)


def test_tool_is_registered_and_calls_spawn_children():
    from app.mcp.builtin_tools import get_conversation_organize_tools
    tools = {t.name: t for t in get_conversation_organize_tools()}
    assert "chat_spawn" in tools and "chat_fork" in tools
    import inspect
    src = inspect.getsource(tools["chat_spawn"].execute)
    assert "spawn_children(" in src and 'scope.get("conversation_id")' in src


def test_description_says_when_a_task_card_is_the_right_tool():
    """Children keep the parent's context and report by chat_post; a Task
    Card is for fixed structure in isolated contexts.  The description has
    to say both (2026-11-22: it used to say "Nothing comes back to you",
    which was false and kept the model from using children for research)."""
    from app.mcp.tools.chat_spawn_tool import ChatSpawnTool
    from app.mcp.builtin_tools import get_builtin_tools_for_category
    d = " ".join(ChatSpawnTool.description.split())
    assert "Nothing comes back" not in d
    assert "report=true" in d and "resumed" in d
    assert "This call does not wait." in d
    assert "task_card_stage" in d and "fixed structure" in d
    # The join it describes is tested in tests/test_spawn_join.py.
    # The tool it points at exists under that name.
    names = {cls().name for cat in ("task_cards", "task_card")
             for cls in (get_builtin_tools_for_category(cat) or [])}
    assert not names or "task_card_stage" in names


def test_stream_chunks_records_the_turns_files():
    src = (ROOT / "app" / "server.py").read_text()
    start = src.index("async def stream_chunks(body):")
    head = src[start:start + 3000]
    assert "note_turn_files(conversation_id, files" in head


# ── what a child inherits (design/context-scopes.md) ──────────────────────
# The parent's user files and the spawning turn's selection arrive as
# content the child owns as ``inherited``; what the parent's model added or
# the parent wrote arrives as handles.  Copying all of it as content, with
# the selection untagged (so it read as user-pinned), made the set grow at
# every level until no prompt fit.

@pytest.mark.parametrize("measure, kind", [(SMALL, "fork"), (LARGE, "handoff")])
async def test_children_keep_the_owner_of_inherited_files(env, measure, kind):
    _src, parent = env
    raw = _disk(B, parent)
    raw["additionalFiles"] = ["user.py", "auto.py", "model.py"]
    raw["_autoAddedFiles"] = ["auto.py", "gone.py"]
    raw["_modelAddedFiles"] = ["model.py"]
    _write(B, parent, raw)
    sp.note_turn_files(parent, ["tab.py"])
    out = await spawn(parent, ITEMS[:1], measure=measure, handoff_document="doc")
    assert out["children"][0]["kind"] == kind
    child = _disk(B, out["children"][0]["conversationId"])
    assert child["additionalFiles"] == ["user.py", "tab.py"] == child["_inheritedFiles"]
    assert set(child["_contextHandles"]) == {"auto.py", "model.py"}
    assert child["_contextHandles"]["auto.py"] == {"reason": "inherited", "from": parent}
    # The child has added and written nothing itself yet.
    assert "_autoAddedFiles" not in child and "_modelAddedFiles" not in child
    from app.utils.chat_context_files import file_owner
    assert file_owner(child, "user.py") == "inherited" and file_owner(child, "x.py") == "user"


async def test_a_child_of_a_parent_with_no_owned_files_has_no_owner_fields(env):
    _src, parent = env
    raw = _disk(B, parent)
    raw["additionalFiles"] = ["user.py"]
    _write(B, parent, raw)
    out = await spawn(parent, ITEMS[:1], measure=LARGE, handoff_document="doc")
    child = _disk(B, out["children"][0]["conversationId"])
    assert child["additionalFiles"] == ["user.py"] == child["_inheritedFiles"]
    assert "_autoAddedFiles" not in child and "_modelAddedFiles" not in child
    assert "_contextHandles" not in child


async def test_files_named_for_a_child_are_its_alone_and_come_first(env):
    _src, parent = env
    raw = _disk(B, parent)
    raw["additionalFiles"] = ["user.py"]
    _write(B, parent, raw)
    out = await spawn(parent, [{**ITEMS[0], "files": ["./brief.py", "user.py"]}, ITEMS[1]])
    one, two = (_disk(B, c["conversationId"]) for c in out["children"])
    assert one["additionalFiles"] == ["brief.py", "user.py"]
    assert two["additionalFiles"] == ["user.py"]            # control: the sibling
    assert set(one["_fileTouches"]) == {"brief.py", "user.py"}   # named: used from the start
    assert "_fileTouches" not in two


async def test_children_come_from_the_stored_selection_whoever_sent_the_turn(env):
    _src, parent = env
    raw = _disk(B, parent)
    raw["_selectedFiles"] = ["mine.py"]
    _write(B, parent, raw)
    sp.note_turn_files(parent, ["some_other_window.py"])      # and gone after a restart
    out = await spawn(parent, ITEMS[:1])
    child = _disk(B, out["children"][0]["conversationId"])
    assert child["additionalFiles"] == ["mine.py"] == child["_inheritedFiles"]
    # The child's own selection starts empty, not absent: the first window
    # that types into it does not add what it has checked.
    assert child["_selectedFiles"] == []


async def test_a_spawn_starts_the_trees_peer_file_index(env):
    from app.storage.chats import ChatStorage
    from app.utils import peer_files
    _src, parent = env
    storage = ChatStorage(get_project_dir(B))
    assert not peer_files.index_path(storage, parent).exists()
    out = await spawn(parent, ITEMS[:1])
    assert peer_files.index_path(storage, parent).exists()
    # What the parent writes afterwards is recorded for its children.
    assert peer_files.record_write(storage, _disk(B, parent), "late.py", 5, "/nonexistent") is True
    child = _disk(B, out["children"][0]["conversationId"])
    assert [e["path"] for e in peer_files.peers_for(storage, child, None)] == ["late.py"]


async def test_malformed_files_refuse_the_call(env):
    _src, parent = env
    n = len(_chat_files())
    with pytest.raises(sp.ChatSpawnError) as e:
        await spawn(parent, [{**ITEMS[0], "files": "a.py"}])
    assert "item 1: files must be a list" in str(e.value) and len(_chat_files()) == n


# ── retained tool results ─────────────────────────────────────────────────

def _threads_in_store(function):
    import sys
    import threading
    names = {t.ident: t.name for t in threading.enumerate()}
    found = []
    for ident, frame in sys._current_frames().items():
        while frame is not None:
            code = frame.f_code
            if code.co_name == function and code.co_filename.endswith("tool_result_store.py"):
                found.append(names.get(ident, "?"))
                break
            frame = frame.f_back
    return found


async def test_retained_results_are_copied_off_the_shared_workers_and_the_record_lock(
        env, tmp_path, monkeypatch):
    """Copying the parent's retained tool results into the children waits for
    the store's lock.  It waited on a default-executor worker (in _prepare)
    while holding the project's chat-record lock (in _write_children), so a
    spawn behind a busy store held a thread every asyncio.to_thread shares
    and held up every chat write in the project.  Here another thread holds
    the store lock and the default executor has one worker: both must stay
    free, and once the store is released each child has its results.
    """
    import os
    import threading
    from concurrent.futures import ThreadPoolExecutor
    from app import context
    from app.plugins.interfaces import EncryptionPolicy
    from app.storage.chats import ChatStorage
    from app.utils import encryption as enc
    from app.utils import tool_result_store as store
    from app.utils.chat_message_ops import chat_record_lock
    _src, parent = env
    # Real AES-GCM for the store only; chat records stay plaintext for _disk.
    encryptor = enc.DataEncryptor()
    encryptor._policy = EncryptionPolicy(enabled=True)
    encryptor._kek, encryptor._kek_id = os.urandom(32), "spawn-test"
    encryptor._keyring = enc.Keyring(tmp_path / "keyring.json")
    encryptor._initialized = True
    encryptor._generate_dek()
    monkeypatch.setattr(store, "get_encryptor", lambda: encryptor)
    project = tmp_path / "proj"
    project.mkdir()

    def keep(text):
        return store.retain(text, project_root=str(project), conversation_id=parent,
                            tool_use_id="t", tool_name="probe")

    named, unnamed = keep("NAMED_IN_TRANSCRIPT"), keep("NOT_IN_TRANSCRIPT")
    raw = _disk(B, parent)
    raw["messages"][1]["content"] = f"first a, see {named['handle']}"
    _write(B, parent, raw)
    copies = []
    real_inherit = store.inherit
    monkeypatch.setattr(store, "inherit", lambda src, dst, *a, **k: (
        copies.append(dst), real_inherit(src, dst, *a, **k))[1])

    held, release, record_lock = threading.Event(), threading.Event(), threading.Event()

    def hold_store():
        with store._locked():
            held.set()
            release.wait(60)

    def take_record_lock():
        with chat_record_lock(ChatStorage(get_project_dir(B))):
            record_lock.set()

    threading.Thread(target=hold_store, daemon=True).start()
    assert held.wait(5)
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-default"))
    spawning = asyncio.ensure_future(spawn(
        parent, [{**ITEMS[0], "context": "full"}, {**ITEMS[1], "context": "handoff"}],
        measure=LARGE, handoff_document="doc"))
    waiting, free, record_lock_free = [], None, False
    try:
        for _ in range(200):
            waiting = _threads_in_store("_inherit")
            if waiting or spawning.done():
                break
            await asyncio.sleep(0.05)
        threading.Thread(target=take_record_lock, daemon=True).start()
        record_lock_free = record_lock.wait(5)
        try:
            free = await asyncio.wait_for(asyncio.to_thread(lambda: "free"), 5)
        except asyncio.TimeoutError:
            pass
    finally:
        loop.set_default_executor(ThreadPoolExecutor(thread_name_prefix="test-default-after"))
        release.set()
    out = await asyncio.wait_for(spawning, 30)
    assert waiting, "the spawn never waited for the store"
    assert record_lock_free, f"the copy held the project's chat-record lock while it waited: {waiting}"
    assert free == "free", f"the copy held the only default-executor worker: {waiting}"
    assert all(name.startswith("ziya-results") for name in waiting), waiting

    assert [c["kind"] for c in out["children"]] == ["fork", "handoff"]
    fork, handoff = (c["conversationId"] for c in out["children"])
    for cid in (fork, handoff):
        await wait_done(cid)
    assert sorted(copies) == sorted([fork, handoff])   # once each: the write did not copy again
    readable = {}
    root_token = context._request_project_root.set(str(project))
    try:
        for cid in (fork, handoff):
            assert _disk(B, cid)["_retainedResultsInheritance"] == {"status": "available"}
            cid_token = context._request_conversation_id.set(cid)
            try:
                readable[cid] = []
                for receipt in (named, unnamed):
                    try:
                        readable[cid].append(store.read_page(receipt["handle"])["text"])
                    except store.RetainedResultError:
                        pass
            finally:
                context._request_conversation_id.reset(cid_token)
    finally:
        context._request_project_root.reset(root_token)
    assert readable == {fork: ["NAMED_IN_TRANSCRIPT"],
                        handoff: ["NAMED_IN_TRANSCRIPT", "NOT_IN_TRANSCRIPT"]}
