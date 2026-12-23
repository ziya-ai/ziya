"""ZIP archives as documents.

A .zip is read like any other document: `extract_document_text` returns a
member listing followed by the content of the text (and extractable
document) members.  These tests cover the extractor, its caps, and every
surface that has to agree a .zip is readable: the binary/processable
classifiers, `read_file_content`, the file-tree token estimate and the
upload route.
"""
import io
import os
import zipfile
import importlib

import pytest

import app.utils.document_extractor as de


def _make_zip(path, members, compression=zipfile.ZIP_DEFLATED):
    with zipfile.ZipFile(path, "w", compression) as zf:
        for name, data in members:
            zf.writestr(name, data)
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


# ── extractor ──────────────────────────────────────────────────────────────

def test_text_members_are_shown_and_binaries_only_listed(tmp_path):
    z = _make_zip(tmp_path / "bundle.zip", [
        ("src/app.py", "print('needle-in-app')\n"),
        ("README.md", "# readme-marker\n"),
        ("img/logo.png", b"\x89PNG\r\n\x1a\n" + b"\x00" * 64),
        ("data/blob.dat", b"\x00\x01\x02\x03" * 100),   # binary by content
        ("emptydir/", ""),
        ("__MACOSX/._app.py", b"\x00junk"),
    ])
    text = de.extract_document_text(z)
    assert text is not None
    assert "ZIP archive: bundle.zip" in text
    assert "needle-in-app" in text
    assert "readme-marker" in text
    # Listed, with the reason their content is absent.
    listing = text.split("=====", 1)[0]
    for name in ("src/app.py", "README.md", "img/logo.png", "data/blob.dat"):
        assert name in listing
    png_line = next(l for l in listing.splitlines() if "img/logo.png" in l)
    dat_line = next(l for l in listing.splitlines() if "data/blob.dat" in l)
    assert "binary" in png_line and "binary" in dat_line
    assert "__MACOSX" not in text
    assert "4 file(s)" in text
    assert "content of 2 shown" in text


def test_traversal_member_name_writes_nothing(tmp_path):
    inner = tmp_path / "inner"
    inner.mkdir()
    z = _make_zip(inner / "evil.zip", [
        ("../../escaped.txt", "escaped-content"),
        ("/abs/also.txt", "abs-content"),
    ])
    before = sorted(p.name for p in tmp_path.rglob("*"))
    text = de.extract_document_text(z)
    # The content is readable as data ...
    assert "escaped-content" in text and "abs-content" in text
    # ... and no file was created anywhere by reading it.
    assert sorted(p.name for p in tmp_path.rglob("*")) == before
    assert not (tmp_path.parent / "escaped.txt").exists()


def test_member_cap_truncates_one_member(tmp_path):
    _reload(ZIYA_ZIP_MAX_MEMBER_CHARS=100, ZIYA_MAX_ZIP_COMPRESSION_RATIO=0)
    z = _make_zip(tmp_path / "big.zip", [
        ("long.txt", "A" * 5000),
        ("short.txt", "short-marker"),
    ])
    text = de.extract_document_text(z)
    assert text.count("A") == 100
    assert "long.txt (truncated)" in text
    long_line = next(l for l in text.splitlines() if l.strip().startswith("long.txt"))
    assert "truncated" in long_line
    assert "short-marker" in text


def test_total_cap_stops_showing_but_keeps_listing(tmp_path):
    _reload(ZIYA_ZIP_MAX_TOTAL_CHARS=150, ZIYA_ZIP_MAX_MEMBER_CHARS=100,
            ZIYA_MAX_ZIP_COMPRESSION_RATIO=0)
    z = _make_zip(tmp_path / "many.zip", [
        ("a.txt", "A" * 100), ("b.txt", "B" * 100), ("c.txt", "C" * 100),
    ])
    text = de.extract_document_text(z)
    assert text.count("A") == 100
    assert text.count("B") == 50
    assert "CCCC" not in text
    c_line = next(l for l in text.splitlines() if l.strip().startswith("c.txt"))
    assert "limit reached" in c_line


def test_listing_cap(tmp_path):
    _reload(ZIYA_ZIP_MAX_LISTED_ENTRIES=3)
    z = _make_zip(tmp_path / "wide.zip", [(f"f{i}.txt", f"v{i}") for i in range(10)])
    text = de.extract_document_text(z)
    assert "7 more file(s) not listed" in text
    assert "10 file(s)" in text


def test_encrypted_member_is_listed_not_read(tmp_path):
    z = _make_zip(tmp_path / "enc.zip", [("secret.txt", "plain-secret")],
                  compression=zipfile.ZIP_STORED)
    # Set the "encrypted" general-purpose flag bit in both headers.
    raw = bytearray(open(z, "rb").read())
    for sig, off in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        i = raw.find(sig)
        assert i >= 0
        raw[i + off] |= 0x01
    open(z, "wb").write(bytes(raw))
    text = de.extract_document_text(z)
    assert text is not None
    line = next(l for l in text.splitlines() if "secret.txt" in l)
    assert "encrypted" in line
    assert "=====" not in text


def test_not_a_zip_returns_none(tmp_path):
    f = tmp_path / "fake.zip"
    f.write_bytes(b"this is not a zip")
    assert de.extract_document_text(str(f)) is None


def test_empty_archive_still_describes_itself(tmp_path):
    z = _make_zip(tmp_path / "empty.zip", [])
    text = de.extract_document_text(z)
    assert "0 file(s)" in text and "(empty archive)" in text


def test_zip_bomb_refused(tmp_path):
    _reload(ZIYA_MAX_ZIP_UNCOMPRESSED_BYTES=1_000_000, ZIYA_MAX_ZIP_COMPRESSION_RATIO=0)
    z = _make_zip(tmp_path / "bomb.zip", [("zeros.txt", b"a" * (20 * 1024 * 1024))])
    assert de.extract_document_text(z) is None
    # Negative control: the guard, not the reader, is what refuses it.
    _reload(ZIYA_MAX_ZIP_UNCOMPRESSED_BYTES=0, ZIYA_MAX_ZIP_COMPRESSION_RATIO=0)
    assert de.extract_document_text(z) is not None


def test_needs_no_optional_library(tmp_path, monkeypatch):
    z = _make_zip(tmp_path / "plain.zip", [("a.txt", "stdlib-only")])
    monkeypatch.setattr(de, "_LIBRARIES_CHECKED", True)
    monkeypatch.setattr(de, "_AVAILABLE_LIBRARIES", {k: False for k in de._AVAILABLE_LIBRARIES})
    assert de.is_document_file(z) is True
    assert "stdlib-only" in de._extract_document_text_impl(z)


def test_nested_docx_is_extracted(tmp_path):
    docx = pytest.importorskip("docx")
    d = docx.Document()
    d.add_paragraph("nested-docx-paragraph")
    buf = io.BytesIO()
    d.save(buf)
    z = _make_zip(tmp_path / "docs.zip", [("spec/design.docx", buf.getvalue())])
    text = de.extract_document_text(z)
    assert "nested-docx-paragraph" in text
    assert "===== spec/design.docx =====" in text


def test_nested_zip_is_listed_only(tmp_path):
    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("deep.txt", "deep-content")
    z = _make_zip(tmp_path / "outer.zip", [("inner.zip", inner.getvalue())],
                  compression=zipfile.ZIP_STORED)
    text = de.extract_document_text(z)
    assert "deep-content" not in text
    line = next(l for l in text.splitlines() if "inner.zip" in l and "bytes" in l)
    assert "binary" in line


# ── seams: every surface that decides whether a .zip is readable ───────────

def test_file_utils_treats_zip_as_readable(tmp_path):
    from app.utils import file_utils
    z = _make_zip(tmp_path / "ctx.zip", [("notes.txt", "context-marker")])
    assert file_utils.is_binary_file(z) is False
    assert file_utils.is_processable_file(z) is True
    assert "context-marker" in file_utils.read_file_content(z)


def test_fast_token_estimate_is_nonzero_and_bounded(tmp_path):
    from app.utils.directory_util import estimate_tokens_fast
    small = _make_zip(tmp_path / "small.zip", [("a.txt", "x" * 4000)])
    est = estimate_tokens_fast(small)
    actual_chars = len(de.extract_document_text(small))
    assert est > 0
    assert actual_chars / 8 <= est <= actual_chars
    # Binary-only archive costs about its listing, not its bytes.
    binz = _make_zip(tmp_path / "bin.zip", [("a.png", os.urandom(200_000))],
                     compression=zipfile.ZIP_STORED)
    assert 0 < estimate_tokens_fast(binz) < 200
    # Never above the extractor's own total cap.
    huge = _make_zip(tmp_path / "huge.zip",
                     [(f"f{i}.txt", os.urandom(30_000).hex()) for i in range(20)])
    assert estimate_tokens_fast(huge) <= (de._ZIP_MAX_TOTAL_CHARS + 60 * 20 + 120) // 4


def test_accurate_token_count_reads_zip(tmp_path):
    from app.utils.directory_util import get_accurate_token_count
    z = _make_zip(tmp_path / "acc.zip", [("a.txt", "word " * 500)])
    assert get_accurate_token_count(z) > 400


@pytest.fixture
def client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.misc_routes import router
    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


def _zip_bytes(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in members:
            zf.writestr(name, data)
    return buf.getvalue()


def test_upload_route_accepts_zip(client):
    assert "zip" in client.get("/api/extract-document/supported-types").json()["extensions"]
    resp = client.post(
        "/api/extract-document",
        files={"file": ("logs.zip", io.BytesIO(_zip_bytes([("run.log", "upload-marker")])),
                        "application/zip")},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "upload-marker" in data["text"]
    # Titled with the uploaded name, not the temporary file's.
    assert "ZIP archive: logs.zip" in data["text"]
    assert data["chars"] == len(data["text"])


def test_upload_route_rejects_invalid_zip(client):
    resp = client.post(
        "/api/extract-document",
        files={"file": ("bad.zip", io.BytesIO(b"not a zip"), "application/zip")},
    )
    assert resp.status_code == 422
    assert resp.json()["error"] == "no_text_extracted"
