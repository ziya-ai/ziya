"""
Muted messages keep a handle in replayed history (app/utils/muted_handles.py).

The model never receives a muted message, but the record keeps it, and
chat_read / recall_tributary read the record.  Each muted run leaves a note
in the history the model does receive, with the record indices and the tb-…
handles of the tool hunts inside it.
"""
import re

from app.utils import muted_handles as mh
from app.utils.tributary_recall import iter_tributaries, recall

F4 = "`" * 4


def _shell(cmd, body):
    return f"{F4}tool:run_shell_command|Shell: {cmd}|bash\n$ {cmd}\n{body}\n{F4}"


HUNT = ("Looking at the parser first.\n\n" + _shell("grep -n parse app.py", "12: def parse")
        + "\n\nOne hit.\n\n" + _shell("sed -n 1,20p app.py", "def parse(x): ...")
        + "\n\nThe parser is in app.py line 12.")


def _rec(*msgs):
    return [{"id": f"m{i}", "role": r, "content": c, "timestamp": 1000 + i,
             **({"muted": True} if mute else {})} for i, (r, c, mute) in enumerate(msgs)]


def _hist(record):
    """What a browser sends: the unmuted messages, without ids or timestamps."""
    return [{"type": "human" if m["role"] == "human" else "ai", "content": m["content"]}
            for m in record if not m.get("muted") and m["role"] in ("human", "assistant")]


RECORD = _rec(
    ("human", "Where is the config loaded from in this service?", False),
    ("assistant", "From cfg.py, via load_config().", False),
    ("human", "Find the parser and tell me which file it lives in.", True),
    ("assistant", HUNT, True),
    ("human", "Now rename load_config to read_config everywhere.", False),
    ("assistant", "Renamed in three files.", False),
)


def test_note_lands_on_message_before_the_run_with_indices_and_handle():
    hist = _hist(RECORD)
    out = mh.annotate(hist, "cid-1", RECORD)
    assert len(out) == len(hist)  # no message of its own
    note_entries = [i for i, m in enumerate(out) if mh.NOTE_PREFIX in m["content"]]
    assert note_entries == [1]  # the reply before the muted turn
    note = out[1]["content"]
    assert out[1]["content"].startswith("From cfg.py")  # appended, not prefixed
    assert 'chat_read(chat_id="cid-1", message_start=2, message_end=3)' in note
    assert "Find the parser" in note
    handle = next(t.handle for t in iter_tributaries({"messages": RECORD}) if t.message_index == 3)
    assert f"{handle} (2 calls)" in note
    # The handle the note gives resolves against the same record.
    r = recall({"messages": RECORD}, handle)
    assert r["found"] and r["muted"] and r["n_calls"] == 2
    assert hist[1]["content"] == "From cfg.py, via load_config()."  # input untouched


def test_no_note_without_muted_messages():
    rec = [dict(m, muted=False) for m in RECORD]
    hist = _hist(rec)
    assert mh.annotate(hist, "cid-1", rec) is hist


def test_run_at_start_is_appended_to_first_message_after_it():
    rec = _rec(("human", "An early question nobody needs any more now.", True),
               ("assistant", "An early answer.", True),
               ("human", "The real question begins the conversation here.", False))
    out = mh.annotate(_hist(rec), "c", rec)
    assert out[0]["content"].startswith("The real question")
    assert "message_start=0, message_end=1" in out[0]["content"]


def test_history_from_another_conversation_gets_nothing():
    other = [{"type": "human", "content": "something else entirely"}]
    assert mh.annotate(other, "c", RECORD) is other


def test_muted_on_record_but_sent_by_the_browser_is_not_noted():
    # The browser unmuted turn 2 before the record caught up: it is in view.
    hist = _hist([dict(m, muted=False) for m in RECORD])
    out = mh.annotate(hist, "c", RECORD)
    assert not any(mh.NOTE_PREFIX in m["content"] for m in out)
    # Positive control: the same record against the history that left it out.
    assert any(mh.NOTE_PREFIX in m["content"] for m in mh.annotate(_hist(RECORD), "c", RECORD))


def test_muted_local_notices_do_not_make_a_run():
    rec = RECORD[:2] + [{"id": "n", "role": "system", "content": "Handoff drafted", "muted": True,
                         "timestamp": 5}] + RECORD[4:]
    out = mh.annotate(_hist(rec), "c", rec)
    assert not any(mh.NOTE_PREFIX in m["content"] for m in out)


def test_short_muted_message_does_not_claim_the_unmuted_one_after_it():
    rec = _rec(("human", "Start the review of the storage layer please.", False),
               ("assistant", "Reviewed.", False),
               ("human", "continue", True),
               ("assistant", "Muted partial reply about storage internals.", True),
               ("human", "continue", False))
    hist = [{"type": h["type"], "content": h["content"]} for h in _hist(rec)]
    out = mh.annotate(hist, "c", rec)
    assert "message_start=2, message_end=3" in out[1]["content"]


def test_note_bytes_are_stable_and_list_content_gets_a_text_block():
    a = mh.annotate(_hist(RECORD), "c", RECORD)
    b = mh.annotate(_hist(RECORD), "c", RECORD)
    assert a == b
    hist = _hist(RECORD)
    hist[1] = {**hist[1], "content": [{"type": "text", "text": hist[1]["content"]}]}
    out = mh.annotate(hist, "c", RECORD)
    assert out[1]["content"][-1]["text"].startswith(mh.NOTE_PREFIX)


def test_seam_build_messages_carries_the_note_to_the_model(monkeypatch):
    """What the model receives: the note on the reply before the muted turn,
    and none of the muted turn's own text."""
    import json
    from app.server import build_messages_for_streaming
    monkeypatch.setattr("app.utils.chat_context_files.get_model_pinned_files",
                        lambda cid: [], raising=False)
    monkeypatch.setattr(mh, "load_record_messages",
                        lambda cid: RECORD if cid == "cid-seam" else [])
    msgs = build_messages_for_streaming(
        question="next?", chat_history=_hist(RECORD), files=[], conversation_id="cid-seam")
    text = json.dumps([m["content"] for m in msgs if m.get("role") in ("user", "assistant")])
    assert "Renamed in three files." in text            # the path ran
    assert 'chat_read(chat_id=\\"cid-seam\\", message_start=2, message_end=3)' in text
    handle = next(t.handle for t in iter_tributaries({"messages": RECORD}) if t.message_index == 3)
    assert handle in text
    assert "The parser is in app.py line 12." not in text  # muted content still not sent


def test_many_handles_are_capped():
    rec = _rec(("human", "First question about the deployment pipeline.", False),
               ("assistant", "Answered.", False),
               *[("assistant" if k % 2 else "human",
                  (HUNT.replace("parse", f"p{k}") if k % 2 else f"Hunt number {k} for the parser please."),
                  True) for k in range(24)],
               ("human", "Last question about the deployment pipeline.", False))
    out = mh.annotate(_hist(rec), "c", rec)
    note = out[1]["content"]
    assert len(re.findall(r"tb-[0-9a-f]{10} \(2 calls\)", note)) == mh.MAX_HANDLES
    assert f"and {12 - mh.MAX_HANDLES} more" in note
