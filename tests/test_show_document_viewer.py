"""show_document: a whole .html file and a .pdf are shown in a viewer.

Seam: ``execute_single_tool`` with the real tool.  For a viewer kind the
``tool_display`` text is the caption (``kind="html"`` / ``kind="pdf"``, which
is what the frontend's ToolBlock dispatches to DocumentViewer on) and one
fallback line; the file's text is in neither the display nor the model's
result.  Asking for source (``render="code"``, a line range) keeps the
code-block path, so the two are told apart by the caption, not by extension.

``resolve_view_pdf`` is what GET /api/v1/drag/pdf serves from: only a file
that is a PDF by name and by content.
"""
import json

import pytest

from app.utils import drag_file_source as dfs
from app.utils import show_document as sd
from tests.test_show_document import _run

PAGE = ("<!doctype html><html><head><title>Q3</title></head><body>\n"
        "<h1>Quarterly outage report</h1>\n"
        "<p>UNIQUE_BODY_SENTENCE the median outage was 41 seconds.</p>\n"
        "</body></html>\n")


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "proj"
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "report.html").write_text(PAGE)
    return root


def _caption_fields(shown: str) -> dict:
    import re
    first = shown.split("\n", 1)[0]
    assert first.startswith(sd.CAPTION_PREFIX)
    return dict(re.findall(r'(\w+)="([^"]*)"', first))


@pytest.mark.asyncio
async def test_whole_html_file_is_a_viewer_block(proj):
    display, model = await _run(proj, {"path": "docs/report.html"})
    shown = display[-1]["result"]
    fields = _caption_fields(shown)
    assert fields["kind"] == "html" and fields["path"] == "docs/report.html"
    assert fields["bytes"] == str(len(PAGE.encode())) and len(fields["sha256"]) == 64
    # The page is fetched by the viewer, not carried in the message.
    assert "UNIQUE_BODY_SENTENCE" not in shown
    summary = json.loads(str(model[-1]["content"]))
    assert summary["kind"] == "html" and summary["render"] == "viewer"
    assert summary["shown_to_user"] is True
    assert "UNIQUE_BODY_SENTENCE" not in str(model[-1]["content"])


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [
    {"render": "code"}, {"start_line": 1, "end_line": 3},
])
async def test_html_source_is_still_shown_on_request(proj, args):
    display, model = await _run(proj, {"path": "docs/report.html", **args})
    shown = display[-1]["result"]
    assert "kind" not in _caption_fields(shown)
    assert "UNIQUE_BODY_SENTENCE" in shown and "html\n" in shown.split("\n", 2)[1] + "\n"
    assert "UNIQUE_BODY_SENTENCE" not in str(model[-1]["content"])


def test_htm_extension_and_markdown_are_told_apart(proj):
    (proj / "a.htm").write_text(PAGE)
    (proj / "a.md").write_text("# T\n\nbody\n")
    htm = sd.show("a.htm", str(proj))
    md = sd.show("a.md", str(proj))
    assert _caption_fields(htm[sd.DISPLAY_KEY])["kind"] == "html"
    assert "kind" not in _caption_fields(md[sd.DISPLAY_KEY])
    assert "body" in md[sd.DISPLAY_KEY]


def test_html_over_the_viewer_limit_is_refused_with_a_way_forward(proj, monkeypatch):
    monkeypatch.setattr(dfs, "MAX_DRAG_FILE_BYTES", 10)
    out = sd.show("docs/report.html", str(proj))
    assert out.get("error") and "line range" in out["message"]


def _write_pdf(path, pages=2):
    pypdf = pytest.importorskip("pypdf")
    w = pypdf.PdfWriter()
    for _ in range(pages):
        w.add_blank_page(width=72, height=72)
    with open(path, "wb") as fh:
        w.write(fh)


@pytest.mark.asyncio
async def test_pdf_is_a_viewer_block(proj):
    _write_pdf(proj / "docs" / "spec.pdf")
    display, model = await _run(proj, {"path": "docs/spec.pdf"})
    shown = display[-1]["result"]
    fields = _caption_fields(shown)
    assert fields["kind"] == "pdf" and fields["path"] == "docs/spec.pdf"
    assert fields["pages"] == "2"
    assert "not rendered inline" not in shown
    summary = json.loads(str(model[-1]["content"]))
    assert summary["kind"] == "pdf" and summary["pages"] == 2 and summary["render"] == "viewer"


# ── what the PDF route may serve ───────────────────────────────────────

@pytest.fixture
def readable(proj, monkeypatch):
    monkeypatch.setattr("app.mcp.tools.fileio._get_all_readable_prefixes", lambda: [])
    return proj


def test_resolve_view_pdf_returns_a_real_pdf_of_any_size(readable, monkeypatch):
    _write_pdf(readable / "docs" / "spec.pdf")
    monkeypatch.setattr(dfs, "MAX_DRAG_FILE_BYTES", 10)   # the drag cap does not apply
    assert dfs.resolve_view_pdf("docs/spec.pdf", str(readable)) == \
        (readable / "docs" / "spec.pdf").resolve()


@pytest.mark.parametrize("name,content,status", [
    ("docs/report.html", None, 415),                 # not a PDF by name
    ("docs/fake.pdf", PAGE.encode(), 415),           # a page named .pdf
    ("docs/missing.pdf", None, 404),
    ("../outside.pdf", None, 403),
])
def test_resolve_view_pdf_refusals(readable, name, content, status):
    if content is not None:
        (readable / name).write_bytes(content)
    with pytest.raises(dfs.DragFileError) as e:
        dfs.resolve_view_pdf(name, str(readable))
    assert e.value.status == status
