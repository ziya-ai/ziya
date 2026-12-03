"""Turn-start bookkeeping writes only the fields it changed, under the record lock.

Three writers run at the start of a turn and edit a few fields of the chat
record: the context budget (``apply_for_turn``), the exclusion reconcile
(``reconcile_context_exclusions``) and the file selection
(``resolve_turn_files``; ``write_selection`` shares its save).  Each wrote
its whole copy of the record back, outside the record lock.  A message a
locked writer appended in between -- a child's report, a join or supervisor
notice -- was put back to what it was at the read, so it was lost, and
``_version`` could go backwards (pre-restart audit, 2026-12-02).

Each test lets a locked write land between the writer's read and its write,
by wrapping the one function all of them open the record through.
"""
import threading

import pytest

from app.utils import auto_context, chat_spawn
from app.utils import context_budget as cb
from app.utils import conversation_selection as cs
from app.utils.chat_context_files import EXCLUDED_FIELD, reconcile_context_exclusions
from app.utils.chat_message_ops import chat_record_lock, record_fields, save_changed_fields

from tests.test_context_selection_tools import env, _record, _set  # noqa: F401 -- env is a fixture


@pytest.fixture(autouse=True)
def _clean():
    cs._reset_for_tests()
    chat_spawn._reset_for_tests()
    yield
    cs._reset_for_tests()
    chat_spawn._reset_for_tests()


def _other_writer(storage, chat_file, mid):
    """What chat_post, a join notice or handoff_write does: a locked
    read-modify-write that appends a message and sets a field of its own."""
    with chat_record_lock(storage):
        raw = storage._read_json(chat_file)
        raw.setdefault("messages", []).append({"id": mid, "role": "peer", "content": "REPORT"})
        raw["handoffDraft"] = {"document": mid}
        raw["_version"] = (raw.get("_version") or 0) + 1000
        storage._write_json(chat_file, raw)
        return raw["_version"]


@pytest.fixture
def between(monkeypatch):
    """``between(action)``: run ``action(storage, chat_file)`` once, after
    the writer under test has read the record and before it writes."""
    real = auto_context._open_chat

    def arm(action):
        state = {}

        def opened(cid, root):
            out = real(cid, root)
            if out is not None and "ran" not in state:
                state["ran"] = True
                state["result"] = action(out[0], out[1])
            return out

        monkeypatch.setattr(auto_context, "_open_chat", opened)
        return state
    return arm


def _turn(env, files, **config):
    return cs.resolve_turn_files(env["cid"], files,
                                 {"config": {"project_root": env["root"], **config}})


# name -> (record fields to start from, the write, what it changed, bumps _version)
WRITERS = {
    "context budget": (
        {"additionalFiles": ["notes.txt", "README.md"], cb.MODEL_OWNER_FIELD: ["README.md"]},
        lambda env: cb.apply_for_turn(env["cid"], ["notes.txt", "README.md"], "", [],
                                      token_of=lambda p: 10, limit=1000, ratio=0.5,
                                      other_tokens=0),
        lambda rec: "README.md" in rec.get(cb.TOUCH_FIELD, {}), True),
    "exclusion reconcile": (
        {EXCLUDED_FIELD: ["README.md"]},
        lambda env: reconcile_context_exclusions(env["cid"], [], env["root"]),
        lambda rec: rec[EXCLUDED_FIELD] == [], False),
    "selection adopted on a first turn": (
        {},
        lambda env: _turn(env, ["README.md"]),
        lambda rec: rec[cs.FIELD] == ["README.md"], True),
    "selection sent with a turn": (
        {cs.FIELD: ["notes.txt"]},
        lambda env: _turn(env, ["README.md"],
                          selection={"conversation_id": env["cid"], "files": ["README.md"]}),
        lambda rec: rec[cs.FIELD] == ["README.md"], True),
    "selection stored by a window": (
        {},
        lambda env: cs.write_selection(env["cid"], env["root"], ["src/main.py"]),
        lambda rec: rec[cs.FIELD] == ["src/main.py"], True),
}


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_a_write_landing_between_the_read_and_the_write_survives(env, between, name):
    fields, write, changed, bumps = WRITERS[name]
    _set(env, _version=1000, messages=[{"id": "h1", "role": "human", "content": "q"}], **fields)
    state = between(lambda storage, chat_file: _other_writer(storage, chat_file, "child-report"))
    write(env)
    rec = _record(env)
    assert state.get("ran")                              # the other write landed mid-way
    assert changed(rec)                                  # and this writer made its change
    assert [m["id"] for m in rec["messages"]] == ["h1", "child-report"]
    assert rec["handoffDraft"] == {"document": "child-report"}
    if bumps:
        assert rec["_version"] > state["result"]
    else:
        assert rec["_version"] == state["result"]        # not put back to 1000


def test_a_record_deleted_meanwhile_is_not_recreated(env, between):
    _set(env, **{EXCLUDED_FIELD: ["README.md"]})
    state = between(lambda storage, chat_file: chat_file.unlink())
    assert reconcile_context_exclusions(env["cid"], [], env["root"]) == ["README.md"]
    assert state.get("ran") and not env["chat_file"].exists()


def test_locked_appends_all_survive_while_selections_are_stored(env):
    storage, chat_file, _chat = auto_context._open_chat(env["cid"], env["root"])
    errors = []

    def appender():
        try:
            for i in range(60):
                _other_writer(storage, chat_file, f"r{i}")
        except Exception as e:  # noqa: BLE001 -- reported below
            errors.append(e)

    thread = threading.Thread(target=appender)
    thread.start()
    stores = 0
    while thread.is_alive():
        cs.write_selection(env["cid"], env["root"],
                           ["README.md"] if stores % 2 else ["src/main.py"])
        stores += 1
    thread.join()
    assert stores > 0 and errors == []
    assert [m["id"] for m in _record(env)["messages"]] == [f"r{i}" for i in range(60)]
    assert _record(env)[cs.FIELD] in (["README.md"], ["src/main.py"])


def test_save_changed_fields_writes_only_what_changed(env):
    storage, chat_file, _chat = auto_context._open_chat(env["cid"], env["root"])
    _set(env, a=1, b={"x": [1]}, gone=True, messages=[{"id": "m1"}], _version=5, lastActiveAt=50)
    rec = storage._read_json(chat_file)
    before = record_fields(rec)
    stamp = (chat_file.read_bytes(), chat_file.stat().st_mtime_ns)
    assert save_changed_fields(storage, chat_file, rec, before) is False
    assert (chat_file.read_bytes(), chat_file.stat().st_mtime_ns) == stamp   # nothing to write

    rec["b"]["x"].append(2)                 # edited in place: `before` holds its own copy
    rec.pop("gone")
    rec["new"] = "n"
    rec["messages"] = []                    # never written from this copy
    rec["_version"], rec["lastActiveAt"] = 3, 40
    _set(env, a=2, messages=[{"id": "m1"}, {"id": "m2"}])    # another writer, meanwhile
    assert save_changed_fields(storage, chat_file, rec, before) is True
    out = _record(env)
    assert out["a"] == 2 and out["b"] == {"x": [1, 2]} and out["new"] == "n" and "gone" not in out
    assert [m["id"] for m in out["messages"]] == ["m1", "m2"]
    assert out["_version"] == 6 and out["lastActiveAt"] == 50     # forward only
