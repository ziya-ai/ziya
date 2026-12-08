"""On later turns the model gets small copies of the most recent rendered
images on the current user message, and a handle note in history
(app/utils/image_thumbnails.py)."""
import base64
import io
import os
import re

import pytest
from PIL import Image

from app.utils import image_store as store
from app.utils import image_thumbnails as it
from app.utils import tool_history_rewrite as thr


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))


def _put(conv="conv-a", size=(1200, 800)):
    image = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    out = io.BytesIO()
    image.save(out, "PNG")
    return store.put(conv, "image/png", base64.b64encode(out.getvalue()).decode("ascii"))


def _tag(ref):
    return f'<img src="{ref["url"]}" alt="Rendered diagram" style="max-width:100%;" />'


def _blocks(msg):
    return msg["content"] if isinstance(msg["content"], list) else []


def _text(msg):
    c = msg["content"]
    return c if isinstance(c, str) else " ".join(
        b.get("text", "") for b in c if isinstance(b, dict))


def test_only_the_images_of_the_reply_being_answered_are_chosen():
    ids = [f"img-{i:016x}" for i in range(12)]
    tag = lambda i: f'<img src="/api/chat-images/c/{i}?size=view" alt="x" />'
    history = [{"type": "human", "content": "q0"},
               {"type": "ai", "content": f"old {tag(ids[0])}"},
               {"type": "human", "content": "q1 " + tag(ids[1])},  # quoted by the user
               {"type": "ai", "content": " ".join(tag(i) for i in ids[2:11])},
               ["assistant", tag(ids[11]) + tag(ids[5])]]         # same reply, tuple form
    got = it.last_reply_image_ids(history)
    assert got == ids[4:11] + [ids[11]]                           # the last 8, each once
    assert len(got) == it.KEEP_LAST_REPLY
    # A trailing copy of the current question does not hide the reply.
    assert it.last_reply_image_ids(history + [{"type": "human", "content": "q2"}]) == got
    # A reply without images after it: none, however many came earlier.
    assert it.last_reply_image_ids(history + [{"type": "human", "content": "q2"},
                                              {"type": "ai", "content": "ok"}]) == []
    assert it.last_reply_image_ids([]) == [] and it.last_reply_image_ids(history, 0) == []


def test_a_thumbnail_is_small_made_once_and_absent_for_an_unknown_image(monkeypatch):
    ref = _put()
    block = store.thumbnail_block(ref["id"], "conv-a")
    assert block["source"]["media_type"] == "image/webp"
    shown = Image.open(io.BytesIO(base64.b64decode(block["source"]["data"])))
    assert max(shown.size) == store.THUMB_EDGE
    # A fork holding the id gets it too.
    assert store.thumbnail_block(ref["id"], "conv-fork") == block
    monkeypatch.setattr(store, "read", lambda *a, **k: pytest.fail("made again"))
    assert store.thumbnail_block(ref["id"], "conv-a") == block
    assert store.thumbnail_block("img-0000000000000000", "conv-a") is None


def test_blocks_are_appended_to_the_last_user_message_in_either_shape():
    blocks = [{"type": "text", "text": "x"}]
    plain = [{"role": "user", "content": "old"}, {"role": "assistant", "content": "a"},
             {"role": "user", "content": "q"}]
    assert it.attach_to_last_user(plain, blocks)
    assert plain[2]["content"] == [{"type": "text", "text": "q"}] + blocks
    assert plain[0]["content"] == "old"
    listed = [{"role": "user", "content": [{"type": "text", "text": "q"}]}]
    it.attach_to_last_user(listed, blocks)
    assert listed[0]["content"] == [{"type": "text", "text": "q"}] + blocks
    empty = [{"role": "user", "content": ""}]
    it.attach_to_last_user(empty, blocks)
    assert empty[0]["content"] == blocks                          # no empty text block
    assert it.attach_to_last_user(plain, []) is False


def _history(refs):
    out = []
    for n, ref in enumerate(refs):
        out.append({"type": "human", "content": f"q{n}"})
        out.append({"type": "ai", "content": f"rendered\n\n{_tag(ref)}\n\ndone{n}"})
    return out


def test_the_assembled_prompt_shows_the_last_replys_copies_for_one_turn(monkeypatch):
    from app.server import build_messages_for_streaming
    refs = [_put() for _ in range(2)]
    monkeypatch.setattr(it, "model_sees_images", lambda info: True)
    history = _history(refs)
    msgs = build_messages_for_streaming("what next?", history, [], "conv-a")
    users = [m for m in msgs if m.get("role") == "user"]
    ids = lambda m: [b["text"][:-1] for b in _blocks(m)
                     if b.get("type") == "text" and re.fullmatch(r"img-[0-9a-f]{16}:", b["text"])]
    images = lambda m: sum(b.get("type") == "image" for b in _blocks(m))
    assert len(users) == 3 and "what next?" in _text(users[-1])
    assert [ids(m) for m in users] == [[], [], [refs[1]["id"]]]   # not the older reply's
    assert [images(m) for m in users] == [0, 0, 1]
    assistant = [_text(m) for m in msgs if m.get("role") == "assistant"]
    assert len(assistant) == 2
    for ref, body in zip(refs, assistant):
        assert "<img" not in body and f'handle="{ref["id"]}"' in body
    # The next turn: what was history is unchanged, and no image is sent.
    later = build_messages_for_streaming(
        "and then?", history + [{"type": "human", "content": "what next?"},
                                {"type": "ai", "content": "ok"}], [], "conv-a")
    later_users = [m for m in later if m.get("role") == "user"]
    assert later_users[1]["content"] == users[1]["content"]
    assert "what next?" in _text(later_users[2])
    assert [images(m) for m in later_users] == [0, 0, 0, 0]
    assert any(f'handle="{refs[1]["id"]}"' in _text(m) for m in later)   # still recallable


def test_a_model_without_vision_gets_the_notes_and_no_thumbnails(monkeypatch):
    from app.server import build_messages_for_streaming
    refs = [_put()]
    monkeypatch.setattr(it, "model_sees_images", lambda info: False)
    msgs = build_messages_for_streaming("what next?", _history(refs), [], "conv-a")
    assert not any(b.get("type") == "image" for m in msgs for b in _blocks(m))
    assert any(f'handle="{refs[0]["id"]}"' in _text(m) for m in msgs)   # control


def test_an_image_that_is_gone_is_left_out(monkeypatch):
    kept, gone = _put(), _put()
    for f in (store._dir("conv-a")).glob(gone["id"] + ".*"):
        f.unlink()
    blocks = it.thumbnail_blocks([gone["id"], kept["id"]], "conv-a")
    assert [b["text"] for b in blocks if b["type"] == "text"] == [it.HEADER, f'{kept["id"]}:']
    assert it.thumbnail_blocks([gone["id"]], "conv-a") == []


def test_a_referenced_image_is_noted_with_the_rewrite_kill_switch_on(monkeypatch):
    monkeypatch.setenv("ZIYA_DISABLE_TOOL_HISTORY_REWRITE", "1")
    assert not thr.is_enabled()
    image_id = "img-0123456789abcdef"
    tag = f'<img src="/api/chat-images/c/{image_id}?size=view" alt="x" />'
    history = [{"type": "human", "content": "q"}, {"type": "ai", "content": f"a {tag} b"}]
    out = thr.rewrite_tool_history(history, elide_redundant=False)
    assert "<img" not in out[1]["content"] and f'handle="{image_id}"' in out[1]["content"]
    untouched = [{"type": "ai", "content": "plain"}]
    assert thr.rewrite_tool_history(untouched) is untouched      # control: identity kept


# ── images the user attached ─────────────────────────────────────────────

def _attachment(size=(900, 600), name="shot.png"):
    image = Image.frombytes("RGB", size, os.urandom(size[0] * size[1] * 3))
    out = io.BytesIO()
    image.save(out, "PNG")
    return {"data": base64.b64encode(out.getvalue()).decode("ascii"),
            "mediaType": "image/png", "filename": name}


def _client_history(old, new):
    return [{"type": "human", "content": "look at this", "images": [old]},
            {"type": "ai", "content": "seen"},
            {"type": "human", "content": "and this", "images": [new]}]


def test_an_answered_messages_attachment_becomes_a_note_and_a_reduced_copy():
    old, new = _attachment(), _attachment(name="new.png")
    history = _client_history(old, new)
    aged = it.age_client_images(history, "conv-a")
    assert history[0]["images"] == [old]                          # the input is not changed
    first, last = aged[0], aged[2]
    [small] = first["images"]
    assert small["mediaType"] == "image/webp" and len(small["data"]) < len(old["data"]) // 4
    [image_id] = re.findall(r'handle="(img-[0-9a-f]{16})"', first["content"])
    assert first["content"].startswith("look at this")
    assert "(shot.png)" in first["content"] and "reduced copy" in first["content"]
    assert last["images"] == [new]                                # sent this turn: kept whole
    # The same message on the next request, and the original behind the handle.
    assert it.age_client_images(history, "conv-a")[0] == first
    blocks, _label = store.recall_blocks(image_id, "conv-a")
    assert blocks[0]["source"]["data"] == old["data"]


def test_an_attachment_that_cannot_be_saved_stays_on_its_message(monkeypatch):
    monkeypatch.setattr(store, "put", lambda *a, **k: None)
    history = _client_history(_attachment(), _attachment())
    assert it.age_client_images(history, "conv-a") == history


def test_the_assembled_prompt_treats_attached_and_rendered_images_alike(monkeypatch):
    from app.server import build_messages_for_streaming
    monkeypatch.setattr(it, "model_sees_images", lambda info: True)
    old, new = _attachment(), _attachment(name="new.png")
    rendered = _put()
    history = _client_history(old, new)
    history[1]["content"] = f"seen\n\n{_tag(rendered)}\n\ndone"
    msgs = build_messages_for_streaming("what next?", history, [], "conv-a")
    users = [m for m in msgs if m.get("role") == "user"]
    image_data = lambda m: [b["source"]["data"] for b in _blocks(m) if b.get("type") == "image"]
    # The answered attachment: a reduced copy and its handle, on its own message.
    assert len(image_data(users[0])) == 1 and old["data"] not in image_data(users[0])
    assert 'handle="img-' in _text(users[0])
    # This turn's attachment is whole; the last reply's rendered image
    # rides on the question, reduced.
    assert image_data(users[1]) == [new["data"]]
    assert it.HEADER in _text(users[-1]) and rendered["id"] in _text(users[-1])
    assert len(image_data(users[-1])) == 1

    monkeypatch.setattr(it, "model_sees_images", lambda info: False)
    plain = build_messages_for_streaming("what next?", history, [], "conv-a")
    assert old["data"] in [d for m in plain for d in image_data(m)]   # control: unchanged
