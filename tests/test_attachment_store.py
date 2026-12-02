"""Attached documents get a path the tools can read
(app/utils/attachment_store.py, design/attachment-handles.md)."""
import os

import pytest

from app.utils import attachment_store as store
from app.utils import chat_context_files as ccf

CID = "0f8fad5b-d9cb-469f-a165-70867728950e"


@pytest.fixture
def limit(monkeypatch):
    def set_limit(n):
        monkeypatch.setattr(ccf, "resolve_auto_add_token_limit", lambda root=None: n)
    set_limit(12500)
    return set_limit


def test_copies_under_the_conversation_and_returns_a_relative_path(tmp_path, limit):
    out = store.save_attachment_text(CID, "notes.md", "hello\nworld\n", str(tmp_path))
    assert out["source"] == "copy"
    assert out["path"].startswith(f".ziya/attachments/{CID}/")
    assert out["path"].endswith("-notes.md")
    assert (tmp_path / out["path"]).read_text() == "hello\nworld\n"
    assert out["chars"] == 12
    assert len(out["sha256"]) == 64
    assert out["inline"] is True


def test_a_file_already_in_the_project_is_referenced_not_copied(tmp_path, limit):
    src = tmp_path / "src" / "deep"
    src.mkdir(parents=True)
    (src / "notes.md").write_text("hello\nworld\n")
    out = store.save_attachment_text(CID, "notes.md", "hello\nworld\n", str(tmp_path))
    assert out["source"] == "project"
    assert out["path"] == "src/deep/notes.md"
    assert not (tmp_path / ".ziya").exists()


def test_a_same_named_file_with_other_content_is_not_referenced(tmp_path, limit):
    (tmp_path / "notes.md").write_text("something else entirely")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "notes.md").write_text("hello\nworle\n")   # same size, other bytes
    out = store.save_attachment_text(CID, "notes.md", "hello\nworld\n", str(tmp_path))
    assert out["source"] == "copy"
    assert (tmp_path / out["path"]).read_text() == "hello\nworld\n"


def test_the_search_skips_copies_and_vendored_trees(tmp_path, limit):
    for d in (".git", "node_modules", ".ziya/attachments/other"):
        (tmp_path / d).mkdir(parents=True)
        (tmp_path / d / "notes.md").write_text("x")
    assert store.find_in_project("notes.md", b"x", str(tmp_path)) is None
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "notes.md").write_text("x")
    assert store.find_in_project("notes.md", b"x", str(tmp_path)) == "docs/notes.md"


def test_the_search_gives_up_when_its_budget_is_spent(tmp_path, limit):
    (tmp_path / "notes.md").write_text("x")
    assert store.find_in_project("notes.md", b"x", str(tmp_path), budget_s=-1) is None


def test_a_large_attachment_is_a_handle_from_the_start(tmp_path, limit):
    limit(100)
    out = store.save_attachment_text(CID, "big.log", "word " * 5000, str(tmp_path))
    assert out["tokens"] > 100
    assert out["inline"] is False
    # The file is on disk either way: that is what the handle points at.
    assert os.path.getsize(tmp_path / out["path"]) == 25000


def test_a_limit_of_zero_disables_the_tier(tmp_path, limit):
    limit(0)
    out = store.save_attachment_text(CID, "big.log", "word " * 5000, str(tmp_path))
    assert out["inline"] is True


def test_same_content_reuses_the_copy_and_different_content_does_not_overwrite(tmp_path, limit):
    a = store.save_attachment_text(CID, "a.txt", "one", str(tmp_path))
    again = store.save_attachment_text(CID, "a.txt", "one", str(tmp_path))
    b = store.save_attachment_text(CID, "a.txt", "two", str(tmp_path))
    assert again["path"] == a["path"]
    assert b["path"] != a["path"]
    assert (tmp_path / a["path"]).read_text() == "one"
    assert (tmp_path / b["path"]).read_text() == "two"
    assert len(list((tmp_path / ".ziya" / "attachments" / CID).iterdir())) == 2


@pytest.mark.parametrize("name", ["../../etc/passwd", "..\\..\\x.txt", "/abs/path.py", ".env", "a/b/c.txt"])
def test_the_file_name_cannot_leave_the_directory(tmp_path, limit, name):
    out = store.save_attachment_text(CID, name, "x", str(tmp_path))
    saved = (tmp_path / out["path"]).resolve()
    assert saved.parent == (tmp_path / ".ziya" / "attachments" / CID).resolve()
    assert not saved.name.startswith(".")


@pytest.mark.parametrize("cid", ["", "../other", "a/b", "x" * 81, None])
def test_a_bad_conversation_id_is_refused_and_nothing_is_written(tmp_path, limit, cid):
    with pytest.raises(ValueError):
        store.save_attachment_text(cid, "a.txt", "x", str(tmp_path))
    assert not (tmp_path / ".ziya").exists()


def test_safe_filename():
    assert store.safe_filename("my report (final).pdf") == "my_report_final_.pdf"
    assert store.safe_filename("") == "attachment.txt"
    assert store.safe_filename("...") == "attachment.txt"
    long = store.safe_filename("x" * 300 + ".json")
    assert len(long) <= 120 and long.endswith(".json")
