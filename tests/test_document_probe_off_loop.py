"""The document-library probe (pandas, pdfplumber imports) must not run on
the event loop for an ordinary file read.

Stall dump 2026-11-28: the first file_read after startup imported pandas
inside FileReadTool.execute on the main thread and held the loop for >4 s.
"""

import asyncio
import threading

import pytest

from app.utils import document_extractor as de
# Loaded before any test patches `de`: file_utils binds
# extract_document_text / is_document_file by name at import, so a first
# import during a monkeypatch would keep the fake for the whole session.
import app.utils.file_utils  # noqa: F401
from app.mcp.tools.fileio import FileReadTool


def test_non_document_extension_never_probes_libraries(tmp_path, monkeypatch):
    f = tmp_path / "a.py"
    f.write_text("x = 1\n")

    def boom():
        raise AssertionError("library probe ran for a non-document file")

    monkeypatch.setattr(de, "_check_libraries", boom)
    assert de.is_document_file(str(f)) is False


def test_document_extension_still_probes_and_matches(tmp_path, monkeypatch):
    f = tmp_path / "a.pdf"
    f.write_bytes(b"%PDF-1.4\n")
    calls = []
    monkeypatch.setattr(de, "_check_libraries", lambda: calls.append(1))
    monkeypatch.setitem(de._AVAILABLE_LIBRARIES, "pypdf", True)
    assert de.is_document_file(str(f)) is True
    assert calls == [1]
    assert de.is_document_file(str(tmp_path / "missing.pdf")) is False


def test_file_read_runs_document_path_off_the_loop_thread(tmp_path, monkeypatch):
    """A real document read must do its probe and extraction in a worker."""
    f = tmp_path / "doc.pdf"
    f.write_bytes(b"%PDF-1.4\n")
    seen = {}

    def fake_is_doc(path):
        seen["probe"] = threading.get_ident()
        return True

    def fake_extract(path):
        seen["extract"] = threading.get_ident()
        return "line one\nline two\n"

    monkeypatch.setattr(de, "is_document_file", fake_is_doc)
    monkeypatch.setattr(de, "extract_document_text", fake_extract)

    async def go():
        seen["loop"] = threading.get_ident()
        return await FileReadTool().execute(path="doc.pdf", _workspace_path=str(tmp_path))

    result = asyncio.run(go())
    assert result["content"] == "line one\nline two\n"
    assert seen["probe"] != seen["loop"]
    assert seen["extract"] != seen["loop"]
