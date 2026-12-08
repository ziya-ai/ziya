"""Read tools build their path allowlist off the event loop (stall report
of 2026-12-07: the loop was in pdf_read_pages -> _get_all_readable_prefixes
-> readable_skill_dirs -> iter_skill_dirs, each stat waiting for the GIL
among ~300 busy threads)."""
import asyncio
import threading
from unittest.mock import patch

import pytest

import app.mcp.tools.dataset_tools as dataset_tools
import app.mcp.tools.fileio as fileio
import app.mcp.tools.pdf_tools as pdf_tools


@pytest.fixture
def root(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n")
    (tmp_path / "d.pdf").write_bytes(b"%PDF-1.4 fake")
    (tmp_path / "t.csv").write_text("x,y\n1,2\n")
    return str(tmp_path)


def _recording(monkeypatch, module):
    seen = []
    monkeypatch.setattr(module, "_get_all_readable_prefixes",
                        lambda: (seen.append(threading.current_thread()), [])[1])
    return seen


def _run(coro):
    async def main():
        return await coro, threading.current_thread()
    return asyncio.run(main())


def test_file_read_validates_off_the_loop(root, monkeypatch):
    seen = _recording(monkeypatch, fileio)
    out, loop = _run(fileio.FileReadTool().execute(path="a.txt", _workspace_path=root))
    assert not out.get("error"), out                     # control: the read worked
    assert seen and seen[0] is not loop


def test_file_list_validates_off_the_loop(root, monkeypatch):
    seen = _recording(monkeypatch, fileio)
    out, loop = _run(fileio.FileListTool().execute(path=".", _workspace_path=root))
    assert not out.get("error"), out
    assert seen and seen[0] is not loop


def test_pdf_tools_validate_off_the_loop(root, monkeypatch):
    seen = _recording(monkeypatch, pdf_tools)
    with patch("app.utils.pdf_rag.PdfIndex.get_or_build", return_value=object()):
        (idx, err), loop = _run(pdf_tools._load_index("d.pdf", {"_workspace_path": root}))
    assert err is None and idx is not None
    assert seen and seen[0] is not loop


def test_dataset_register_validates_off_the_loop(root, monkeypatch):
    seen = _recording(monkeypatch, dataset_tools)
    out, loop = _run(dataset_tools.DatasetRegisterTool().execute(path="t.csv", _workspace_path=root))
    assert not out.get("error"), out
    assert seen and seen[0] is not loop


def test_an_outside_path_is_still_refused(root, tmp_path_factory, monkeypatch):
    other = tmp_path_factory.mktemp("outside") / "x.txt"
    other.write_text("no")
    _recording(monkeypatch, fileio)
    out, _ = _run(fileio.FileReadTool().execute(path=str(other), _workspace_path=root))
    assert out.get("error") is True
