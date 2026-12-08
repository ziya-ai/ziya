"""The file watcher decides a path is ignored before it opens the file.

``on_modified`` and ``on_created`` called ``is_processable_file`` (which
opens the file and reads its first kilobyte) before the ignore check, so
every append to a job journal under ``.ziya/`` and every write in an
ignored build directory cost an open and a read on the watcher's dispatch
thread (stall dump of 2026-12-06).
"""
from types import SimpleNamespace

import pytest

import app.utils.file_watcher as fw
from app.utils.file_state_manager import FileStateManager


@pytest.fixture
def project(tmp_path, monkeypatch):
    (tmp_path / ".gitignore").write_text("build/\n")
    for rel in (".ziya/jobs/job_1/journal.jsonl", "build/out.o", "src/main.py"):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
    opened = []
    monkeypatch.setattr(fw, "is_processable_file", lambda path: (opened.append(path), False)[1])
    return tmp_path, fw.FileChangeHandler(FileStateManager(), str(tmp_path)), opened


@pytest.mark.parametrize("handler_name", ["on_modified", "on_created"])
@pytest.mark.parametrize("rel", [".ziya/jobs/job_1/journal.jsonl", "build/out.o"])
def test_an_ignored_path_is_not_opened(project, handler_name, rel):
    root, handler, opened = project
    control = str(root / "src" / "main.py")
    getattr(handler, handler_name)(SimpleNamespace(is_directory=False, src_path=control))
    assert opened == [control]                       # control: a tracked file is inspected
    getattr(handler, handler_name)(SimpleNamespace(is_directory=False, src_path=str(root / rel)))
    assert opened == [control]                       # the ignored one was not
