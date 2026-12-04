"""Writers of a chat record change it under the record lock, as it is on disk.

The context tools, the record of files a conversation wrote, the reference
list, ``ChatStorage.touch/update/add_message``, the global flag and the
user's edit of a handoff draft each read the record, computed a change and
wrote their whole copy back, outside the record lock.  A message another
writer appended in between (a child's report, a post) was erased, as was a
change the other writer made to the same field, and a writer already inside
its own locked read-modify-write erased theirs.  They now go through
``chat_message_ops.edit_record``: read, change and write while the lock is
held.

Each writer is run with another writer's locked write started on a second
thread the first time the record is read.  If the reader does not hold the
lock, that write lands at once, between the read and the write; if it does,
the write waits and lands afterwards.  Either way both must survive.
"""
import asyncio
import threading
from pathlib import Path

import pytest

from app.models.chat import ChatUpdate, Message
from app.storage.base import BaseStorage
from app.storage.chats import ChatStorage
from app.utils import auto_context
from app.utils import conversation_references as refs
from app.utils.chat_message_ops import chat_record_lock, edit_record

from tests.test_context_selection_tools import env, _record, _set  # noqa: F401 -- env is a fixture

WAIT = 0.3
OTHER_REF = refs.reference_id("url", "https://other.example/doc")
README_REF = refs.reference_id("file", "README.md")


@pytest.fixture
def store(env, monkeypatch):
    project_dir = env["chat_file"].parent.parent
    monkeypatch.setenv("ZIYA_HOME", str(project_dir.parent.parent))
    return {**env, "storage": ChatStorage(project_dir), "pid": project_dir.name}


def _other_writer(chat_file):
    """What chat_post or a join notice does, plus a change to two fields the
    writers under test also change."""
    storage = ChatStorage(chat_file.parent.parent)
    with chat_record_lock(storage):
        raw = storage._read_json(chat_file)
        raw.setdefault("messages", []).append(
            {"id": "child-report", "role": "peer", "content": "REPORT", "timestamp": 2})
        raw["additionalFiles"] = list(raw.get("additionalFiles") or []) + ["src/main.py"]
        raw.setdefault(refs.REFERENCES_FIELD, {})[OTHER_REF] = {
            "id": OTHER_REF, "kind": "url", "locator": "https://other.example/doc",
            "provenance": "pinned", "added_turn": 1, "uses": [], "title": None}
        raw["_version"] = (raw.get("_version") or 0) + 1000
        storage._write_json(chat_file, raw)


@pytest.fixture
def meanwhile(store, monkeypatch):
    """``meanwhile()`` arms the next read of the record: another writer's
    locked write is started on a second thread and given WAIT seconds."""
    real = BaseStorage._read_json
    main = threading.current_thread()
    state = {}

    def arm():
        def read(self, path):
            data = real(self, path)
            if (data and "thread" not in state and Path(path) == store["chat_file"]
                    and threading.current_thread() is main):
                state["thread"] = threading.Thread(target=_other_writer, args=(store["chat_file"],))
                state["thread"].start()
                state["thread"].join(WAIT)
            return data
        monkeypatch.setattr(BaseStorage, "_read_json", read)
        return state
    return arm


def _tool(cls, **kwargs):
    return asyncio.run(cls().execute(**kwargs))


def _add_file(s):
    from app.mcp.tools.context_management import ContextAddFileTool
    assert _tool(ContextAddFileTool, path="README.md").get("success") is True


def _remove_file(s):
    from app.mcp.tools.context_management import ContextRemoveFileTool
    assert _tool(ContextRemoveFileTool, path="notes.txt").get("success") is True


def _wrote_file(s):
    out = auto_context.record_conversation_write(
        s["cid"], s["root"], str(Path(s["root"]) / "README.md"), None, "file_write")
    assert out and out["tier"] == "included"


def _clear_auto(s):
    assert auto_context.clear_auto_added(s["cid"], s["root"])["removed"] == ["README.md"]


def _turn_end(s):
    out = refs.record_turn(s["cid"], s["root"],
                           [{"kind": "file", "locator": "README.md", "tool": "file_read"}], "done", 1)
    assert out == {"picked_up": 1, "read": 1, "cited": 0}


def _pin(s):
    assert refs.pin_reference(s["cid"], s["root"], "https://example.com/spec")["provenance"] == "pinned"


def _promote(s):
    assert refs.promote_reference(s["cid"], s["root"], README_REF)["provenance"] == "pinned"


def _unpin(s):
    assert refs.unpin_reference(s["cid"], s["root"], README_REF) is True


def _update(s):
    assert s["storage"].update(s["cid"], ChatUpdate(title="renamed")).title == "renamed"


def _add_message(s):
    chat = s["storage"].add_message(
        s["cid"], Message(id="m-new", role="human", content="next", timestamp=3))
    assert chat is not None


def _touch(s):
    assert s["storage"].touch(s["cid"]) is not None


def _drop_context(s):
    s["storage"].remove_context_from_all_chats("ctx1")


def _set_global(s):
    from app.api.chats import set_chat_global
    assert set_chat_global(s["pid"], s["cid"], {"isGlobal": True}).isGlobal is True


def _edit_draft(s):
    from app.api.handoff import DocumentBody, edit_draft
    assert edit_draft(s["pid"], s["cid"], DocumentBody(document="the draft"))["ok"] is True


_PICKED = {README_REF: {"id": README_REF, "kind": "file", "locator": "README.md",
                        "provenance": "picked_up", "added_turn": 1, "uses": [], "title": None}}

# name -> (record fields to start from, the write, what it changed)
WRITERS = {
    "context_add_file": (
        {}, _add_file,
        lambda r: "README.md" in r["additionalFiles"] and r["_modelAddedFiles"] == ["README.md"]),
    "context_remove_file": (
        {}, _remove_file, lambda r: "notes.txt" not in r["additionalFiles"]),
    "a file the conversation wrote": (
        {}, _wrote_file,
        lambda r: "README.md" in r["additionalFiles"] and r["_autoAddedFiles"] == ["README.md"]),
    "clearing the files it wrote": (
        {"additionalFiles": ["notes.txt", "README.md"], "_autoAddedFiles": ["README.md"]},
        _clear_auto, lambda r: "README.md" not in r["additionalFiles"] and r["_autoAddedFiles"] == []),
    "references at the end of a turn": (
        {}, _turn_end, lambda r: r[refs.REFERENCES_FIELD][README_REF]["uses"][0]["kind"] == "read"),
    "pinning a reference": (
        {}, _pin,
        lambda r: any(x["locator"] == "https://example.com/spec" for x in r[refs.REFERENCES_FIELD].values())),
    "promoting a reference": (
        {refs.REFERENCES_FIELD: _PICKED}, _promote,
        lambda r: r[refs.REFERENCES_FIELD][README_REF]["provenance"] == "pinned"),
    "removing a reference": (
        {refs.REFERENCES_FIELD: _PICKED}, _unpin,
        lambda r: README_REF not in r[refs.REFERENCES_FIELD]),
    "ChatStorage.update": ({}, _update, lambda r: r["title"] == "renamed"),
    "ChatStorage.add_message": (
        {}, _add_message, lambda r: "m-new" in [m["id"] for m in r["messages"]]),
    "ChatStorage.touch": ({"lastActiveAt": 5}, _touch, lambda r: r["lastActiveAt"] > 5),
    "a context removed from every chat": (
        {"contextIds": ["ctx1", "ctx2"]}, _drop_context, lambda r: r["contextIds"] == ["ctx2"]),
    "the global flag": (
        {}, _set_global,
        lambda r: r["isGlobal"] is True and any(m.get("projectChange") for m in r["messages"])),
    "the user's edit of the handoff draft": (
        {}, _edit_draft, lambda r: r["handoffDraft"]["document"] == "the draft"),
}


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_another_writers_change_survives_this_one(store, meanwhile, name):
    fields, write, changed = WRITERS[name]
    _set(store, _version=1000,
         messages=[{"id": "h1", "role": "human", "content": "q", "timestamp": 1}], **fields)
    state = meanwhile()
    write(store)
    assert "thread" in state                             # the other write was started mid-way
    state["thread"].join(10)
    assert not state["thread"].is_alive()
    rec = _record(store)
    assert changed(rec)                                  # this writer made its change
    ids = [m["id"] for m in rec["messages"]]
    assert ids[0] == "h1" and "child-report" in ids      # the other writer's message is kept
    assert "src/main.py" in rec["additionalFiles"]       # and its change to a shared field
    assert OTHER_REF in rec[refs.REFERENCES_FIELD]
    assert rec["_version"] > 2000                        # past both writes


def test_appends_from_two_writers_all_survive(store):
    storage, cid, chat_file = store["storage"], store["cid"], store["chat_file"]
    errors = []

    def poster():
        try:
            for i in range(40):
                with chat_record_lock(ChatStorage(chat_file.parent.parent)) as _:
                    raw = storage._read_json(chat_file)
                    raw["messages"].append({"id": f"p{i}", "role": "peer", "content": "x", "timestamp": i})
                    storage._write_json(chat_file, raw)
        except Exception as e:  # noqa: BLE001 -- reported below
            errors.append(e)

    thread = threading.Thread(target=poster)
    thread.start()
    for i in range(40):
        assert storage.add_message(cid, Message(id=f"a{i}", role="human", content="y", timestamp=i))
        assert storage.update(cid, ChatUpdate(title=f"t{i}"))
    thread.join(30)
    assert errors == [] and not thread.is_alive()
    ids = [m["id"] for m in _record(store)["messages"]]
    assert sorted(ids) == sorted([f"p{i}" for i in range(40)] + [f"a{i}" for i in range(40)])
    assert _record(store)["title"] == "t39"


# ── edit_record ───────────────────────────────────────────────────────────

def test_edit_record_holds_the_lock_from_its_read_to_its_write(store):
    storage, chat_file = store["storage"], store["chat_file"]
    seen = {}

    def edit(record):
        other = threading.Thread(target=_other_writer, args=(chat_file,))
        other.start()
        other.join(WAIT)
        seen["waiting"], seen["thread"] = other.is_alive(), other
        record["title"] = "edited"
        return True

    assert edit_record(storage, chat_file, edit) is True
    assert seen["waiting"] is True                       # the other writer could not get in
    seen["thread"].join(10)
    rec = _record(store)
    assert rec["title"] == "edited" and [m["id"] for m in rec["messages"]] == ["child-report"]


def test_edit_record_writes_nothing_when_declined_or_when_there_is_no_record(store):
    storage, chat_file = store["storage"], store["chat_file"]
    before = (chat_file.read_bytes(), chat_file.stat().st_mtime_ns)
    assert edit_record(storage, chat_file, lambda record: False) is False
    assert (chat_file.read_bytes(), chat_file.stat().st_mtime_ns) == before
    missing = storage._chat_file("no-such-chat")
    called = []
    assert edit_record(storage, missing, lambda record: called.append(1) or True) is None
    assert called == [] and not missing.exists()         # never creates a record


def test_edit_record_moves_the_version_forward_and_touch_is_optional(store):
    storage, chat_file = store["storage"], store["chat_file"]
    far = 10 ** 15
    _set(store, _version=far, lastActiveAt=far)
    assert edit_record(storage, chat_file, lambda record: True) is True
    rec = _record(store)
    assert rec["_version"] == far + 1 and rec["lastActiveAt"] == far
    _set(store, _version=7, lastActiveAt=7)
    assert edit_record(storage, chat_file, lambda record: True, touch=False) is True
    rec = _record(store)
    assert rec["_version"] > 7 and rec["lastActiveAt"] == 7
    assert edit_record(storage, chat_file, lambda record: True) is True
    assert _record(store)["lastActiveAt"] > 7


def test_an_error_in_the_edit_releases_the_lock_and_writes_nothing(store):
    storage, chat_file = store["storage"], store["chat_file"]
    before = chat_file.read_bytes()

    def edit(record):
        record["title"] = "half done"
        raise ValueError("no")

    with pytest.raises(ValueError):
        edit_record(storage, chat_file, edit)
    assert chat_file.read_bytes() == before
    assert edit_record(storage, chat_file, lambda record: True) is True     # the lock is free


def test_taking_the_lock_twice_on_one_thread_raises_instead_of_waiting(store, tmp_path):
    storage = store["storage"]
    elsewhere = ChatStorage(tmp_path / "another_project")
    with chat_record_lock(storage):
        with pytest.raises(RuntimeError, match="already held"):
            with chat_record_lock(ChatStorage(store["chat_file"].parent.parent)):
                pass
        with chat_record_lock(elsewhere):                # another project's lock is its own
            pass
    with chat_record_lock(storage):                      # released, and usable again
        pass


# ── ChatStorage behaviour that must not have changed ──────────────────────

def test_update_applies_declared_fields_only_and_leaves_the_rest_of_the_record(store):
    storage, cid = store["storage"], store["cid"]
    _set(store, _beads=[{"id": "b1"}], messages=[
        {"id": "m1", "role": "assistant", "content": "a", "timestamp": 1, "parts": [{"type": "text"}]}])
    chat = storage.update(cid, ChatUpdate(title="t2", injected="x"))
    rec = _record(store)
    assert chat.title == "t2" and rec["title"] == "t2" and "injected" not in rec
    assert rec["_beads"] == [{"id": "b1"}] and rec["messages"][0]["parts"] == [{"type": "text"}]


def test_a_missing_or_expired_chat_is_not_written(store):
    storage, cid, chat_file = store["storage"], store["cid"], store["chat_file"]
    assert storage.update("no-such-chat", ChatUpdate(title="x")) is None
    assert storage.touch("no-such-chat") is None
    assert not storage._chat_file("no-such-chat").exists()
    storage._enforcer = type("Expired", (), {"is_expired": lambda *a, **k: True})()
    assert storage.update(cid, ChatUpdate(title="x")) is None
    assert not chat_file.exists()                        # removed, as get() does
