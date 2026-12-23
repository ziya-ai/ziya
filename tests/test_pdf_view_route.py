"""GET /api/v1/drag/pdf: a PDF the app's own page can frame.

Seam: the route (app/api/drag_helper.py) behind SecurityHeadersMiddleware
(app/middleware/security_headers.py).  Every other response says
``X-Frame-Options: DENY`` and ``frame-ancestors 'none'``, which is why a PDF
could not be shown in an <iframe>: Chromium refuses the frame (measured,
with the blob: alternative, which the page's ``default-src 'self'`` and
``object-src 'none'`` refuse as well).  Only a 200 application/pdf from this
one path is sent framable; its refusals and every other route are not.

An <iframe> cannot send X-Project-Root, so the route takes ``root``.
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import drag_helper
from app.middleware.security_headers import SecurityHeadersMiddleware
from app.middleware.project_context import ProjectContextMiddleware


@pytest.fixture
def root(tmp_path, monkeypatch):
    pypdf = pytest.importorskip("pypdf")
    w = pypdf.PdfWriter()
    w.add_blank_page(width=72, height=72)
    with open(tmp_path / "spec.pdf", "wb") as fh:
        w.write(fh)
    (tmp_path / "page.html").write_text("<script>alert(1)</script>")
    (tmp_path / "fake.pdf").write_text("<script>alert(1)</script>")
    (tmp_path / "notes.md").write_text("# hi\n")
    monkeypatch.setattr("app.mcp.tools.fileio._get_all_readable_prefixes", lambda: [])
    return tmp_path


def client():
    app = FastAPI()
    app.include_router(drag_helper.router)
    app.add_middleware(ProjectContextMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    return TestClient(app)


def test_pdf_is_served_inline_and_framable_by_the_app(root):
    r = client().get("/api/v1/drag/pdf", params={"path": "spec.pdf", "root": str(root)})
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/pdf")
    assert r.content.startswith(b"%PDF-")
    assert r.headers["content-disposition"].startswith("inline")
    assert r.headers["x-frame-options"] == "SAMEORIGIN"
    assert r.headers["content-security-policy"] == "frame-ancestors 'self'"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_header_root_works_too(root):
    r = client().get("/api/v1/drag/pdf", params={"path": "spec.pdf"},
                     headers={"X-Project-Root": str(root)})
    assert r.status_code == 200


@pytest.mark.parametrize("params,status", [
    ({"path": "page.html"}, 415),
    ({"path": "fake.pdf"}, 415),
    ({"path": "missing.pdf"}, 404),
    ({"path": "../x.pdf"}, 403),
])
def test_refusals_are_not_framable(root, params, status):
    r = client().get("/api/v1/drag/pdf", params={**params, "root": str(root)})
    assert r.status_code == status
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_no_root_and_a_root_that_is_not_a_directory_are_refused(root):
    assert client().get("/api/v1/drag/pdf", params={"path": "spec.pdf"}).status_code == 400
    r = client().get("/api/v1/drag/pdf",
                     params={"path": "spec.pdf", "root": str(root / "spec.pdf")})
    assert r.status_code == 400


def test_other_routes_stay_unframable(root):
    r = client().get("/api/v1/drag/file", params={"path": "notes.md"},
                     headers={"X-Project-Root": str(root)})
    assert r.status_code == 200
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert "object-src 'none'" in r.headers["content-security-policy"]
