"""Tar archives (.tar, .tar.gz/.tgz, .tar.bz2/.tbz2, .tar.xz/.txz) as documents.

Same contract as tests/test_zip_extraction.py: `extract_document_text`
returns a member listing followed by the content of the readable members.
Covers the reader, the decompression bound (a tar has no central directory,
so it is enforced while streaming), and every surface that must agree the
file is readable.
"""
import bz2
import gzip
import importlib
import io
import lzma
import os
import tarfile

import pytest

import app.utils.document_extractor as de

FORMATS = [("a.tar", "w"), ("a.tar.gz", "w:gz"), ("a.tgz", "w:gz"),
           ("a.tar.bz2", "w:bz2"), ("a.tbz2", "w:bz2"),
           ("a.tar.xz", "w:xz"), ("a.txz", "w:xz")]


def _add(tf, name, data):
    if isinstance(data, str):
        data = data.encode()
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tf.addfile(info, io.BytesIO(data))


def _make_tar(path, members, mode="w:gz"):
    with tarfile.open(path, mode) as tf:
        for name, data in members:
            _add(tf, name, data)
    return str(path)


def _reload(**env):
    for k, v in env.items():
        os.environ[k] = str(v)
    importlib.reload(de)


_ENV_KEYS = (
    "ZIYA_ZIP_MAX_TOTAL_CHARS", "ZIYA_ZIP_MAX_MEMBER_CHARS",
    "ZIYA_ZIP_MAX_LISTED_ENTRIES", "ZIYA_MAX_ZIP_UNCOMPRESSED_BYTES",
    "ZIYA_MAX_ZIP_COMPRESSION_RATIO", "ZIYA_MAX_DOCUMENT_DISK_BYTES",
)


@pytest.fixture(autouse=True)
def _restore_caps():
    yield
    for k in _ENV_KEYS:
        os.environ.pop(k, None)
    importlib.reload(de)


# ── reader ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fname,mode", FORMATS)
def test_every_variant_is_read(tmp_path, fname, mode):
    t = _make_tar(tmp_path / fname, [
        ("src/app.py", "print('needle-in-app')\n"),
        ("img/logo.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64),
        ("data/blob.dat", b"\x00\x01\x02\x03" * 100),
        ("._app.py", b"\x00appledouble"),
    ], mode)
    assert de.archive_kind(t) == "tar"
    text = de.extract_document_text(t)
    assert text is not None
    assert f"TAR archive: {fname}" in text
    assert "needle-in-app" in text
    listing = text.split("=====", 1)[0]
    png = next(l for l in listing.splitlines() if "img/logo.png" in l)
    dat = next(l for l in listing.splitlines() if "data/blob.dat" in l)
    assert "binary" in png and "binary" in dat
    assert "._app.py" not in text
    assert "3 file(s)" in text and "content of 1 shown" in text


def test_archive_kind_is_by_full_suffix():
    assert de.archive_kind("x/Logs.TAR.GZ") == "tar"
    assert de.archive_kind("x.zip") == "zip"
    for name in ("notes.gz", "a.bz2", "a.xz", "a.tar.zst", "tarball", "a.py"):
        assert de.archive_kind(name) is None, name


def test_links_and_traversal_names_touch_nothing(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("outside-secret")
    inner = tmp_path / "inner"
    inner.mkdir()
    path = inner / "evil.tar"
    with tarfile.open(path, "w") as tf:
        _add(tf, "../../escaped.txt", "escaped-content")
        link = tarfile.TarInfo("link-to-secret")
        link.type = tarfile.SYMTYPE
        link.linkname = str(secret)
        tf.addfile(link)
        hard = tarfile.TarInfo("hard")
        hard.type = tarfile.LNKTYPE
        hard.linkname = "../../escaped.txt"
        tf.addfile(hard)
    before = sorted(p.name for p in tmp_path.rglob("*"))
    text = de.extract_document_text(str(path))
    assert "escaped-content" in text          # readable as data
    assert "outside-secret" not in text       # the symlink is not followed
    link_line = next(l for l in text.splitlines() if "link-to-secret" in l)
    assert "link or special" in link_line
    assert text.count("===== end") == 1       # the hard link shows no content
    assert sorted(p.name for p in tmp_path.rglob("*")) == before
    assert not (tmp_path.parent / "escaped.txt").exists()


def test_member_and_total_caps(tmp_path):
    _reload(ZIYA_ZIP_MAX_TOTAL_CHARS=150, ZIYA_ZIP_MAX_MEMBER_CHARS=100)
    t = _make_tar(tmp_path / "many.tgz", [
        ("a.txt", "Q" * 5000), ("b.txt", "J" * 100), ("c.txt", "K" * 100),
    ])
    text = de.extract_document_text(t)
    assert text.count("Q") == 100 and "a.txt (truncated)" in text
    assert text.count("J") == 50
    assert "KKKK" not in text
    c_line = next(l for l in text.splitlines() if l.strip().startswith("c.txt"))
    assert "limit reached" in c_line


def test_stops_reading_once_nothing_more_can_be_shown(tmp_path):
    _reload(ZIYA_ZIP_MAX_TOTAL_CHARS=10, ZIYA_ZIP_MAX_LISTED_ENTRIES=2)
    t = _make_tar(tmp_path / "wide.tgz", [(f"f{i}.txt", "x" * 50) for i in range(10)])
    text = de.extract_document_text(t)
    assert "listing stopped here" in text
    assert "f1.txt" in text and "f2.txt" not in text
    # Control: with room in the listing, every member is still visited.
    _reload(ZIYA_ZIP_MAX_TOTAL_CHARS=10, ZIYA_ZIP_MAX_LISTED_ENTRIES=1000)
    text = de.extract_document_text(t)
    assert "f9.txt" in text and "listing stopped" not in text


def test_decompression_bomb_refused_while_streaming(tmp_path):
    _reload(ZIYA_MAX_ZIP_UNCOMPRESSED_BYTES=1_000_000)
    t = _make_tar(tmp_path / "bomb.tgz", [("zeros.txt", b"a" * (20 * 1024 * 1024))])
    assert os.path.getsize(t) < 200_000
    text, reason = de._render_tar(t)
    assert text is None and "uncompressed cap" in reason
    assert de.extract_document_text(t) is None
    # Control: the bound, not the reader, is what refuses it.
    _reload(ZIYA_MAX_ZIP_UNCOMPRESSED_BYTES=0)
    assert de.extract_document_text(t) is not None


def test_ratio_cap_applies_past_the_floor_only(tmp_path):
    t = _make_tar(tmp_path / "rep.tgz", [("rep.txt", b"a" * 2_000_000)])
    assert 2_000_000 / os.path.getsize(t) > 200   # over the ratio, far under the floor
    assert de.extract_document_text(t) is not None
    de._TAR_RATIO_FLOOR_BYTES = 100_000
    text, reason = de._render_tar(t)
    assert text is None and "ratio" in reason


def test_not_a_tar_returns_none(tmp_path):
    f = tmp_path / "fake.tar"
    f.write_bytes(b"this is not a tar " * 100)
    assert de.extract_document_text(str(f)) is None
    g = tmp_path / "text.tar.gz"
    g.write_bytes(gzip.compress(b"just gzipped text, no tar inside\n" * 50))
    assert de.extract_document_text(str(g)) is None


def test_cut_off_archive_shows_what_was_read(tmp_path):
    t = _make_tar(tmp_path / "cut.tgz", [("first.txt", "first-marker")] + [
        (f"r{i}.txt", os.urandom(20_000).hex()) for i in range(8)])
    raw = open(t, "rb").read()
    open(t, "wb").write(raw[: len(raw) // 2])
    text = de.extract_document_text(t)
    assert text is not None
    assert "first-marker" in text
    assert "truncated or damaged" in text
    assert "r7.txt" not in text


def test_empty_archive_still_describes_itself(tmp_path):
    t = _make_tar(tmp_path / "empty.tar", [], "w")
    text = de.extract_document_text(t)
    assert "0 file(s)" in text and "(empty archive)" in text


def test_nested_docx_is_extracted_and_nested_archive_is_not(tmp_path):
    docx = pytest.importorskip("docx")
    d = docx.Document()
    d.add_paragraph("nested-docx-paragraph")
    buf = io.BytesIO()
    d.save(buf)
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w") as tf:
        _add(tf, "deep.txt", "deep-content")
    t = _make_tar(tmp_path / "docs.tar.xz",
                  [("spec/design.docx", buf.getvalue()), ("inner.tar", inner.getvalue())], "w:xz")
    text = de.extract_document_text(t)
    assert "nested-docx-paragraph" in text
    assert "deep-content" not in text.split("=====", 1)[1]
    line = next(l for l in text.splitlines() if "inner.tar" in l and "bytes" in l)
    assert "binary" in line


def test_needs_no_optional_library(tmp_path, monkeypatch):
    t = _make_tar(tmp_path / "plain.tgz", [("a.txt", "stdlib-only")])
    monkeypatch.setattr(de, "_LIBRARIES_CHECKED", True)
    monkeypatch.setattr(de, "_AVAILABLE_LIBRARIES", {k: False for k in de._AVAILABLE_LIBRARIES})
    assert de.is_document_file(t) is True
    assert "stdlib-only" in de._extract_document_text_impl(t)


# ── seams ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("fname,mode", [("ctx.tar", "w"), ("ctx.tar.gz", "w:gz"), ("ctx.txz", "w:xz")])
def test_file_utils_and_token_counts_treat_tar_as_readable(tmp_path, fname, mode):
    from app.utils import file_utils
    from app.utils.directory_util import (
        estimate_tokens_fast, get_accurate_token_count, get_folder_structure)
    t = _make_tar(tmp_path / fname, [("notes.txt", "context-marker " * 300)], mode)
    assert file_utils.is_binary_file(t) is False
    assert file_utils.is_processable_file(t) is True
    assert "context-marker" in file_utils.read_file_content(t)
    assert 0 < estimate_tokens_fast(t) <= (de._ZIP_MAX_TOTAL_CHARS + 120) // 4
    assert get_accurate_token_count(t) > 300
    assert get_folder_structure(str(tmp_path), [], 3)[fname]["token_count"] > 0


def test_plain_gz_in_the_tree_is_not_a_document(tmp_path):
    from app.utils import file_utils
    g = tmp_path / "notes.gz"
    g.write_bytes(gzip.compress(b"hello"))
    assert de.is_document_file(str(g)) is False
    assert file_utils.is_binary_file(str(g)) is True


def test_file_read_tool_returns_the_listing(tmp_path):
    import asyncio
    from app.mcp.tools.fileio import FileReadTool
    _make_tar(tmp_path / "b.tar.bz2", [("a/n.txt", "tool-marker")], "w:bz2")
    r = asyncio.run(FileReadTool().execute(path="b.tar.bz2", _workspace_path=str(tmp_path)))
    assert "TAR archive: b.tar.bz2" in r["content"] and "tool-marker" in r["content"]


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.misc_routes import router
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _tar_bytes(members, mode):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tf:
        for name, data in members:
            _add(tf, name, data)
    return buf.getvalue()


@pytest.mark.parametrize("fname,mode", FORMATS)
def test_upload_route_accepts_every_variant(client, fname, mode):
    exts = client.get("/api/extract-document/supported-types").json()["extensions"]
    # The frontend routes on the last extension of the name.
    assert fname.rsplit(".", 1)[1] in exts
    resp = client.post("/api/extract-document", files={
        "file": (fname, io.BytesIO(_tar_bytes([("run.log", "upload-marker")], mode)),
                 "application/octet-stream")})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "upload-marker" in data["text"]
    assert f"TAR archive: {fname}" in data["text"]
    assert data["chars"] == len(data["text"])


@pytest.mark.parametrize("fname,payload", [
    ("notes.gz", gzip.compress(b"plain text")),
    ("notes.bz2", bz2.compress(b"plain text")),
    ("notes.xz", lzma.compress(b"plain text")),
    ("bad.tar", b"not a tar"),
])
def test_upload_route_rejects_non_tar(client, fname, payload):
    resp = client.post("/api/extract-document", files={
        "file": (fname, io.BytesIO(payload), "application/octet-stream")})
    assert resp.status_code == 422
    body = resp.json()
    assert body["error"] == "no_text_extracted"
    assert "not a readable tar archive" in body["message"]
