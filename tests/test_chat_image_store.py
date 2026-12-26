"""Rendered images are saved once and the transcript carries a URL
(app/utils/image_store.py).

Flight reports of 2026-12-07: one turn's text reached 102 MB and one stored
message 77 MB with 311 inline images, and the tabs holding them died.
"""
import asyncio
import base64
import inspect
import io
import os

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from app.utils import image_store as store
from app.utils import tool_history_rewrite as thr


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


def _png(w, h, noise=False):
    image = (Image.frombytes("RGB", (w, h), os.urandom(w * h * 3)) if noise
             else Image.new("RGB", (w, h), (9, 9, 9)))
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


def _b64(raw):
    return base64.b64encode(raw).decode("ascii")


def test_a_small_image_is_served_as_it_is_and_a_large_one_scaled():
    small, big = _png(200, 100), _png(2400, 1600, noise=True)
    assert len(big) > 20 * store.VIEW_PASSTHROUGH_BYTES          # control: it is large
    a = store.put("conv-a", "image/png", _b64(small), "small one")
    b = store.put("conv-a", "image/png", _b64(big), "big one")
    assert store.is_image_id(a["id"]) and a["url"] == f"/api/chat-images/conv-a/{a['id']}?size=view"
    assert store.read("conv-a", a["id"], "view") == (small, "image/png")
    view, media = store.read("conv-a", b["id"], "view")
    assert media == "image/webp" and len(view) < len(big) // 4
    assert max(Image.open(io.BytesIO(view)).size) == store.VIEW_EDGE
    assert store.read("conv-a", b["id"], "full") == (big, "image/png")


def test_reads_are_confined_to_the_named_conversation_and_valid_ids(home):
    ref = store.put("conv-a", "image/png", _b64(_png(50, 50)))
    assert store.read("conv-a", ref["id"]) is not None            # control
    assert store.read("conv-b", ref["id"]) is None
    assert store.read("../conv-a", ref["id"]) is None
    assert store.read("conv-a", "img-../../../etc/passwd") is None
    assert store.read("conv-a", ref["id"], "huge") is None
    assert store.put("../evil", "image/png", "AAAA") is None
    assert store.put(None, "image/png", "AAAA") is None
    assert not (home / "evil").exists()


def test_the_oldest_images_go_when_a_conversation_is_over_its_limit(monkeypatch):
    first = store.put("conv-a", "image/png", _b64(_png(50, 50)))
    monkeypatch.setattr(store, "MAX_IMAGES", 1)
    second = store.put("conv-a", "image/png", _b64(_png(60, 60)))
    assert store.read("conv-a", first["id"]) is None
    assert store.read("conv-a", second["id"]) is not None


def test_the_route_serves_both_sizes_and_locks_down_what_it_serves():
    from app.routes.chat_image_routes import router
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    big = _png(2400, 1600, noise=True)
    ref = store.put("conv-a", "image/png", _b64(big))
    view = client.get(ref["url"])
    assert view.status_code == 200 and view.headers["content-type"] == "image/webp"
    assert "default-src 'none'" in view.headers["content-security-policy"]
    assert view.headers["x-content-type-options"] == "nosniff"
    full = client.get(store.url("conv-a", ref["id"], "full"))
    assert full.content == big and full.headers["content-type"] == "image/png"
    assert client.get(store.url("conv-b", ref["id"])).status_code == 404
    assert client.get(store.url("conv-a", "img-0000000000000000")).status_code == 404
    assert client.get(store.url("conv-a", ref["id"], "huge")).status_code == 422


def test_the_route_is_registered_on_the_server():
    import app.server as server
    from tests.route_paths import route_paths
    paths = route_paths(server.app)
    assert "/api/chat-images/{conversation_id}/{image_id}" in paths


def test_a_referenced_image_is_replayed_as_a_note_with_its_handle():
    image_id = "img-0123456789abcdef"
    tag = (f'<img src="/api/chat-images/conv-a/{image_id}?size=view" alt="Rendered diagram" '
           'style="max-width:100%;border-radius:8px;margin:8px 0;" />')
    out = thr.elide_inline_images(f"before\n\n{tag}\n\nafter")
    assert "<img" not in out and "/api/chat-images/" not in out
    assert f'recall_image with handle="{image_id}"' in out
    assert out.startswith("before") and out.endswith("after")
    # Control: an inline image still gets the old note, and other text is untouched.
    inline = '<img src="data:image/png;base64,AAAA" />'
    assert thr.elide_inline_images(inline) == thr.INLINE_IMAGE_NOTE
    plain = "see /api/chat-images/ in the docs"
    assert thr.elide_inline_images(plain) == plain


def test_recall_image_returns_the_saved_original_when_memory_has_none():
    from app.mcp.tools.diagram_render import RecallImageTool
    from app.utils import image_recall
    image_recall.clear()
    big = _png(2400, 1600, noise=True)
    ref = store.put("conv-parent", "image/png", _b64(big), "the big render")
    result = asyncio.run(RecallImageTool().execute(handle=ref["id"]))
    images = [b for b in result["content"] if b.get("type") == "image"]
    assert base64.b64decode(images[0]["source"]["data"]) == big   # the original, not the view
    text = " ".join(b.get("text", "") for b in result["content"] if b.get("type") == "text")
    assert "the big render" in text
    missing = asyncio.run(RecallImageTool().execute(handle="img-ffffffffffffffff"))
    assert "No retained image" in missing["content"][0]["text"]   # control: a miss is a miss


def test_deleting_a_conversation_deletes_its_images(tmp_path, home):
    from app.storage.chats import ChatStorage
    ref = store.put("conv-gone", "image/png", _b64(_png(50, 50)))
    kept = store.put("conv-kept", "image/png", _b64(_png(50, 50)))
    assert (home / "chat_images" / "conv-gone").is_dir()          # control
    ChatStorage(tmp_path / "project").delete("conv-gone")
    assert not (home / "chat_images" / "conv-gone").exists()
    assert store.read("conv-gone", ref["id"]) is None
    assert store.read("conv-kept", kept["id"]) is not None


def test_the_tool_result_saves_the_image_and_sends_a_reference():
    import app.tool_execution as te
    src = inspect.getsource(te)
    save = src.index("image_store.put, ctx.conversation_id, _media,")
    fallback = src.index("display_data_uri, _media, _src['data'])")
    assert save < src.index("if _image_ref is None:") < fallback  # inline only as a fallback
    assert "**({'image_ref': _image_ref} if _image_ref else {})," in src
    renderer = os.path.join(os.path.dirname(te.__file__), "..", "frontend", "src",
                            "utils", "renderToolPart.ts")
    text = open(renderer, encoding="utf-8").read()
    assert "imageRef: event.image_ref," in text
    assert "imageRefUrl(part.imageRef) ?? part.imageData" in text


# Stall reports of 2026-12-08: every default-executor worker was in _evict,
# which globbed the whole directory once per image already saved.

def _saved_images(directory, n):
    directory.mkdir(parents=True)
    for i in range(n):
        for ext in ("json", "full", "view", "thumb"):
            path = directory / f"img-{i:016x}.{ext}"
            path.write_bytes(b"x" * 10)
            os.utime(path, (1000 + i, 1000 + i))


def test_saving_an_image_lists_the_directory_once(home, monkeypatch):
    from pathlib import Path
    directory = home / "chat_images" / "conv-big"
    _saved_images(directory, 40)
    listed, real = [], os.scandir
    monkeypatch.setattr(store.os, "scandir", lambda p: (listed.append(str(p)), real(p))[1])
    monkeypatch.setattr(Path, "glob", lambda *a, **k: pytest.fail("globbed the directory"))
    ref = store.put("conv-big", "image/png", _b64(_png(20, 20)))
    assert ref is not None                                        # control: the save ran
    assert listed == [str(directory)]
    assert len(list(os.listdir(directory))) == 40 * 4 + 2         # under the limits: nothing removed


def test_eviction_removes_the_oldest_images_with_all_their_files(home, monkeypatch):
    directory = home / "chat_images" / "conv-full"
    _saved_images(directory, 10)
    (directory / "img-0000000000000009.full.tmp").write_bytes(b"x")
    monkeypatch.setattr(store, "MAX_IMAGES", 8)
    store._evict(directory)
    left = sorted(os.listdir(directory))
    assert not [n for n in left if n.startswith(("img-0000000000000000.", "img-0000000000000001."))]
    assert len([n for n in left if n.endswith(".json")]) == 8
    assert "img-0000000000000002.thumb" in left and "img-0000000000000009.full.tmp" in left
    monkeypatch.setattr(store, "MAX_BYTES", 45)                   # four images of 40 bytes: one fits
    store._evict(directory)
    assert [n for n in sorted(os.listdir(directory)) if n.endswith(".json")] == ["img-0000000000000009.json"]
