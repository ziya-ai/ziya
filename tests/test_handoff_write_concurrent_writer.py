"""handoff_write must not write back a stale copy of the chat record.

The tool resolved the record, built the draft, and wrote the whole record it
had read, without the record lock.  Every other backend writer (chat_post,
the server-turn checkpoint writer, bulk sync) re-reads under
``chat_record_lock``.  On a conversation other writers are busy on -- the top
of a spawn tree receiving its children's posts while "Ask the model to draft
it" runs beside it -- that is a lost update in both directions: a message
appended between the tool's read and its write is erased, and a draft written
inside another writer's read-modify-write is erased by that writer.

FAILS against the version of ``_persist`` that wrote ``chat_data`` as read.
"""
from app.utils.chat_message_ops import chat_record_lock
from tests.test_handoff_tools import env, run, _record  # noqa: F401  (fixture)


def _append_post(env, text):
    """What chat_post does: re-read under the lock, append, write."""
    storage, cid = env["storage"], env["cid"]
    with chat_record_lock(storage):
        path = storage._chat_file(cid)
        raw = storage._read_json(path)
        raw["messages"].append({"id": "post-" + text, "role": "system", "content": text})
        raw["_version"] = int(raw["_version"]) + 1
        storage._write_json(path, raw)


def test_a_message_appended_after_the_tool_read_the_record_survives(env, monkeypatch):
    from app.mcp.tools import handoff_tools as ht

    real_resolve = ht._resolve_chat_for_request

    def resolve_then_another_writer_lands(kwargs):
        ctx = real_resolve(kwargs)
        _append_post(env, "child report")      # lands after the tool's read
        return ctx

    monkeypatch.setattr(ht, "_resolve_chat_for_request", resolve_then_another_writer_lands)
    r = run(ht.HandoffWriteTool().execute(document="## State\nhalf done", mode="replace"))
    assert r.get("ok"), r

    rec = _record(env)
    # The draft was saved ...
    assert rec["handoffDraft"]["document"].startswith("## State")
    # ... and the other writer's message is still there, counted in the draft.
    assert [m["id"] for m in rec["messages"]][-1] == "post-child report"
    assert rec["handoffDraft"]["sourceMessageCount"] == 3


def test_positive_control_plain_write_still_saves(env):
    from app.mcp.tools import handoff_tools as ht
    r = run(ht.HandoffWriteTool().execute(document="## State\nx", mode="replace"))
    assert r.get("ok") and r["action"] == "created"
    assert len(_record(env)["messages"]) == 2
