"""A capture must never ship the root error boundary instead of the transcript.

Reported 2026-12-22: a PDF export produced a PDF of the "Something went
wrong" panel.  /print sits under the full provider stack, which keeps
syncing after the transcript reports `complete`; an error there let
RootErrorBoundary replace the page between readiness and page.pdf().
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import pdf_exporter as PE

BOUNDARY = {
    "rootPresent": False,
    "status": None,
    "text": "Something went wrong\nA background sync operation encountered an error.",
    "detail": "TypeError: Cannot read properties of undefined (reading 'id')",
}
RENDERED = {
    "console_log": ["[log] fine", "[error] 💥 ROOT CRASH — TypeError: boom"],
    "pageerror_log": ["TypeError: boom"],
}


def _session(page):
    s = PE.ConversationRenderSession.__new__(PE.ConversationRenderSession)
    s._lock = asyncio.Lock()
    s._ensure_browser = AsyncMock()
    s._browser = MagicMock()
    s._browser.new_page = AsyncMock(return_value=page)
    s._open_and_render = AsyncMock(return_value=RENDERED)
    return s


def _page(intact_answer):
    page = MagicMock()
    page.emulate_media = AsyncMock()
    page.close = AsyncMock()
    page.pdf = AsyncMock(return_value=b"%PDF-fake")

    async def evaluate(js, *args):
        if js == PE._RENDER_INTACT_JS:
            return intact_answer
        if js == PE._SELF_CONTAINED_HTML_JS:
            return "<!DOCTYPE html><html></html>"
        return None

    page.evaluate = AsyncMock(side_effect=evaluate)
    return page


def test_pdf_capture_refuses_a_page_the_error_boundary_replaced():
    page = _page(BOUNDARY)
    with pytest.raises(RuntimeError) as exc:
        asyncio.run(_session(page).capture_pdf({"title": "t"}, outline=False, metadata={}))
    msg = str(exc.value)
    assert "Something went wrong" in msg
    assert "reading 'id'" in msg              # the boundary's own error text
    assert "TypeError: boom" in msg           # pageerror log reaches the user
    page.pdf.assert_not_awaited()
    page.close.assert_awaited_once()


def test_pdf_capture_runs_when_the_transcript_is_intact(monkeypatch):
    monkeypatch.setattr(PE, "_apply_document_metadata", lambda b, m: b)
    page = _page(None)
    out = asyncio.run(_session(page).capture_pdf({"title": "t"}, outline=False, metadata={}))
    assert out == b"%PDF-fake"
    page.pdf.assert_awaited_once()
    assert any(c.args and c.args[0] == PE._RENDER_INTACT_JS
               for c in page.evaluate.await_args_list)


def test_html_export_refuses_a_page_the_error_boundary_replaced():
    page = _page(BOUNDARY)
    with pytest.raises(RuntimeError, match="Something went wrong"):
        asyncio.run(_session(page).extract_export_html({"title": "t"}))
    assert not any(c.args and c.args[0] == PE._SELF_CONTAINED_HTML_JS
                   for c in page.evaluate.await_args_list)


def test_html_export_runs_when_the_transcript_is_intact():
    page = _page(None)
    out = asyncio.run(_session(page).extract_export_html({"title": "t"}))
    assert out.startswith("<!DOCTYPE html>")


def test_unreadable_check_answer_does_not_block_the_capture():
    """A mocked or odd answer is 'no opinion', like the goto status guard."""
    page = _page(MagicMock())
    asyncio.run(PE._assert_render_intact(page, None, "x"))
