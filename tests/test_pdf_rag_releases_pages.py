"""Indexing a PDF does not hold every page's parsed objects at once.

pdfplumber keeps what it parsed for a page (a dict per character) until the
document is closed.  The index build walked every page inside one ``with``,
twice, so the whole document's objects were live together.  Measured on a
58-page specification: 274,770 objects tracked by the collector, against
2,897 with each page released.  A full collection stops every thread for a
time proportional to that heap; the stall reports of 2026-12-13 show 16 s
and 19 s collections during index builds, one started inside pdfplumber.
"""
import sys
import types

import pytest

from app.utils import pdf_rag


class FakePage:
    def __init__(self, n, images=()):
        self.n = n
        self._images = list(images)
        self.closed = 0
        self.read_after_close = False

    def extract_text(self):
        self.read_after_close |= bool(self.closed)
        return f"Figure {self.n}: a caption\npage {self.n}"

    @property
    def images(self):
        self.read_after_close |= bool(self.closed)
        return self._images

    def close(self):
        self.closed += 1


class FakePdf:
    def __init__(self, pages):
        self.pages = pages

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def doc(monkeypatch):
    img = {"x0": 1, "top": 2, "x1": 3, "bottom": 4}
    pages = [FakePage(1), FakePage(2, [img]), FakePage(3)]
    fake = types.ModuleType("pdfplumber")
    fake.open = lambda path: FakePdf(pages)
    monkeypatch.setitem(sys.modules, "pdfplumber", fake)
    monkeypatch.setattr(pdf_rag, "_count_tokens", len)
    return pages


def test_every_page_is_released_after_its_text_is_taken(doc):
    out = pdf_rag._extract_pages_text("x.pdf")
    assert [p["page"] for p in out] == [1, 2, 3]                 # the walk ran
    assert [p["text"] for p in out] == [f"Figure {n}: a caption\npage {n}" for n in (1, 2, 3)]
    assert [p["has_images"] for p in out] == [False, True, False]
    assert [p.closed for p in doc] == [1, 1, 1]
    assert not any(p.read_after_close for p in doc)             # released last, not first


def test_the_caption_pass_releases_pages_with_and_without_images(doc):
    texts = [p.extract_text() for p in doc]
    for p in doc:
        p.closed = 0
    out = pdf_rag._extract_image_captions("x.pdf", texts)
    assert out == [{"page": 2, "index": 0, "bbox": [1.0, 2.0, 3.0, 4.0],
                    "caption": "Figure 2: a caption"}]
    assert [p.closed for p in doc] == [1, 1, 1]


def test_a_page_range_releases_only_the_pages_it_read(doc):
    out = pdf_rag._extract_page_ranges("x.pdf", [(2, 3)])
    assert [p["page"] for p in out] == [2, 3]
    assert [p.closed for p in doc] == [0, 1, 1]


def test_an_older_pdfplumber_page_is_flushed_and_a_bare_one_is_left_alone():
    class Old:
        flushed = 0

        def flush_cache(self):
            self.flushed += 1

    old = Old()
    pdf_rag._release_page(old)
    assert old.flushed == 1
    pdf_rag._release_page(object())                              # no method: no error

    class Broken:
        def close(self):
            raise RuntimeError("already closed")

    pdf_rag._release_page(Broken())                              # never fails the build


def _pdf(pages, lines):
    """A minimal PDF of ``pages`` pages of text, with a correct xref table."""
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for n in range(pages):
        text = b"BT /F1 10 Tf 40 800 Td " + b"".join(
            b"(page %d line %d lorem ipsum dolor sit amet) Tj 0 -18 Td " % (n, i)
            for i in range(lines)) + b"ET"
        objs.append(b"<< /Length %d >>\nstream\n%s\nendstream" % (len(text), text))
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents %d 0 R "
                    b"/Resources << /Font << /F1 3 0 R >> >> >>" % len(objs))
        kids.append(b"%d 0 R" % len(objs))
    objs[1] = b"<< /Type /Pages /Count %d /Kids [%s] >>" % (pages, b" ".join(kids))
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


def test_releasing_pages_bounds_the_heap_of_a_real_document(tmp_path):
    """End to end: pdfplumber itself, on a PDF written here."""
    pdfplumber = pytest.importorskip("pdfplumber")
    import gc

    path = tmp_path / "doc.pdf"
    path.write_bytes(_pdf(pages=30, lines=40))

    def held(release):
        gc.collect()
        base = len(gc.get_objects())
        with pdfplumber.open(str(path)) as pdf:
            for page in pdf.pages:
                assert page.extract_text()
                if release:
                    pdf_rag._release_page(page)
            return len(gc.get_objects()) - base

    kept, released = held(False), held(True)
    assert kept > 20_000                                         # the walk really parsed characters
    assert released < kept / 10
