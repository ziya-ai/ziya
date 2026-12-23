"""Opening a malformed PDF with pypdf must not print one warning per xref entry.

pypdf logs ``Ignoring wrong pointing object N G (offset O)`` for every
cross-reference entry that does not point at an object header, then reads
the file anyway.  A PDF whose xref lists its objects at offset 0 therefore
printed one line per object (hundreds) whenever Ziya opened it.

Ziya raises the ``pypdf`` logger to ERROR, but until this fix only inside
``document_extractor._check_libraries``.  That ran as a side effect of the
first ``is_document_file`` call on ANY path, until 6da49fcf made
``is_document_file`` check the extension first.  After that, the folder
scan's token estimate (``estimate_tokens_fast`` -> ``should_use_pdf_rag``)
opened PDFs with pypdf before anything had set the level.

Every check runs in a FRESH interpreter: in this process an earlier test
may already have called ``_check_libraries`` and set the level, which would
make the assertions pass whether or not the fix is present.
"""
import io
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pypdf = pytest.importorskip("pypdf")

REPO_ROOT = Path(__file__).resolve().parents[1]
_WARNING = "Ignoring wrong pointing object"

# Counts the warning on a root handler (pypdf's loggers propagate to root)
# and counts PdfReader constructions, so a quiet result can be told apart
# from a path that never opened the PDF.
_PRELUDE = textwrap.dedent(
    """
    import json, logging, sys
    sys.path.insert(0, {root!r})
    hits = []
    class _H(logging.Handler):
        def emit(self, r):
            if r.getMessage().startswith({warning!r}):
                hits.append(r.getMessage())
    logging.getLogger().addHandler(_H())
    import pypdf
    opened = []
    _Orig = pypdf.PdfReader
    class _Counting(_Orig):
        def __init__(self, *a, **k):
            opened.append(1)
            super().__init__(*a, **k)
    pypdf.PdfReader = _Counting
    """
)
_REPORT = "\nprint(json.dumps({'hits': len(hits), 'opened': len(opened)}))\n"


def _bad_pdf(path: Path, pages: int = 70) -> Path:
    """A PDF whose xref table lists every in-use object at offset 0."""
    w = pypdf.PdfWriter()
    for _ in range(pages):
        w.add_blank_page(612, 792)
    buf = io.BytesIO()
    w.write(buf)
    data = buf.getvalue()
    at = data.rindex(b"\nxref\n")
    tail = re.sub(rb"\d{10} 00000 n", b"0000000000 00000 n", data[at:])
    path.write_bytes(data[:at] + tail)
    return path


def _run(body: str) -> dict:
    code = _PRELUDE.format(root=str(REPO_ROOT), warning=_WARNING) + body + _REPORT
    proc = subprocess.run(
        [sys.executable, "-c", code], cwd=str(REPO_ROOT),
        capture_output=True, text=True, timeout=180,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_fixture_triggers_the_warning_under_default_logging(tmp_path):
    """Positive control: the fixture produces the reported flood."""
    pdf = _bad_pdf(tmp_path / "bad.pdf")
    out = _run(f"pypdf.PdfReader({str(pdf)!r}).pages\n")
    assert out["opened"] == 1
    assert out["hits"] >= 70, out


def test_folder_scan_token_estimate_is_quiet(tmp_path):
    """The scan's per-file entry point, first thing in a fresh process."""
    pdf = _bad_pdf(tmp_path / "scan_target.pdf")
    out = _run(
        "from app.utils.directory_util import estimate_tokens_fast\n"
        f"estimate_tokens_fast({str(pdf)!r})\n"
    )
    assert out["opened"] >= 1, "the token estimate never opened the PDF"
    assert out["hits"] == 0, out


def test_pdf_rag_page_reads_are_quiet(tmp_path):
    """The pdf_* tools' readers (pdf_rag) on their own."""
    pdf = _bad_pdf(tmp_path / "rag_target.pdf")
    out = _run(
        "from app.utils import pdf_rag\n"
        f"pdf_rag.should_use_pdf_rag({str(pdf)!r})\n"
    )
    assert out["opened"] >= 1
    assert out["hits"] == 0, out


def test_show_document_pdf_page_count_is_quiet(tmp_path):
    """show_document reads a PDF's page count with pypdf."""
    pdf = _bad_pdf(tmp_path / "shown.pdf")
    out = _run(
        "from app.utils.show_document import build_display\n"
        f"build_display('shown.pdf', {str(pdf)!r})\n"
    )
    assert out["opened"] == 1
    assert out["hits"] == 0, out


def test_document_extractor_still_quiets_pypdf(tmp_path):
    """The original install point keeps working."""
    pdf = _bad_pdf(tmp_path / "extract_target.pdf")
    out = _run(
        "from app.utils import document_extractor as de\n"
        "de._check_libraries()\n"
        f"pypdf.PdfReader({str(pdf)!r}).pages\n"
    )
    assert out["opened"] == 1
    assert out["hits"] == 0, out
