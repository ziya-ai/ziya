"""Promoting a light PDF index does not deadlock on its own build lock.

Stall report of 2026-12-06: four default-executor threads were parked in
``PdfIndex.build`` at ``with lock``; two had come through
``search -> ensure_full``.  ``ensure_full`` (and ``build_light``'s
fallback) call ``build`` while holding the per-key build lock, and the
lock was not reentrant, so the thread waited on itself for the life of the
server and every later reader of that PDF queued behind it.
"""
import threading

import app.utils.pdf_rag as pdf_rag
from app.utils.pdf_rag import PdfIndex


def _pages(n):
    return [{"page": i, "text": f"page {i} needle", "token_count": 3} for i in range(1, n + 1)]


def _stub(monkeypatch, tmp_path, page_count):
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 stub")
    monkeypatch.setattr(pdf_rag, "_BUILD_LOCKS", {})
    monkeypatch.setattr(pdf_rag, "_cache_key_for", lambda path: ("k", tmp_path / "cache"))
    monkeypatch.setattr(pdf_rag, "_extract_native_outline", lambda path: ([], {}, page_count))
    monkeypatch.setattr(pdf_rag, "_extract_page_ranges", lambda path, ranges: _pages(2))
    monkeypatch.setattr(pdf_rag, "_extract_pages_text", lambda path, page_count_hint=0: _pages(40))
    monkeypatch.setattr(pdf_rag, "_extract_image_captions", lambda path, pages_text: [])
    return str(pdf)


def _finishes(fn, within=10.0):
    out = {}
    t = threading.Thread(target=lambda: out.setdefault("value", fn()), daemon=True)
    t.start()
    t.join(within)
    return (not t.is_alive()), out.get("value")


def test_ensure_full_promotes_a_light_index(monkeypatch, tmp_path):
    path = _stub(monkeypatch, tmp_path, page_count=40)
    light = PdfIndex.build_light(path)
    assert light is not None and light.is_light            # the path under test exists
    done, full = _finishes(light.ensure_full)
    assert done, "ensure_full never returned: it waits on the build lock it holds"
    assert full.is_light is False and full.meta["page_count"] == 40
    # ... and the next reader of the same PDF is not queued behind it.
    done, again = _finishes(lambda: PdfIndex.get_or_build(path))
    assert done and again is not None and not again.is_light


def test_build_light_falls_back_to_a_full_build_without_a_page_count(monkeypatch, tmp_path):
    path = _stub(monkeypatch, tmp_path, page_count=0)
    done, idx = _finishes(lambda: PdfIndex.build_light(path))
    assert done, "build_light never returned from its fallback to build"
    assert idx is not None and not idx.is_light
