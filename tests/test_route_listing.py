"""tests/route_listing.py lists routes that arrive through include_router.

FastAPI 0.165 keeps them out of ``app.routes`` (an ``_IncludedRouter``
resolves them lazily), so a test that read ``app.routes`` reported a served
route as not mounted.  Paired with requests, so the listing is checked
against what the app actually serves.
"""
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from tests.route_listing import mounted_paths, mounted_routes


def _app():
    inner = APIRouter(prefix="/inner")
    inner.get("/leaf/{lid}")(lambda lid: {"lid": lid})
    outer = APIRouter(prefix="/api/v1")
    outer.post("/things")(lambda: {"ok": True})
    outer.include_router(inner)
    app = FastAPI()
    app.get("/direct")(lambda: {"ok": True})
    app.include_router(outer)
    return app


def test_lists_direct_included_and_nested_routes_that_are_served():
    app = _app()
    client = TestClient(app)
    assert client.get("/direct").status_code == 200
    assert client.post("/api/v1/things").status_code == 200
    assert client.get("/api/v1/inner/leaf/7").status_code == 200
    routes = {(p, frozenset(m)) for p, m in mounted_routes(app)}
    assert ("/direct", frozenset({"GET"})) in routes
    assert ("/api/v1/things", frozenset({"POST"})) in routes
    assert ("/api/v1/inner/leaf/{lid}", frozenset({"GET"})) in routes


def test_an_unmounted_route_is_not_listed():
    app = _app()
    assert TestClient(app).get("/api/v1/missing").status_code == 404
    assert "/api/v1/missing" not in mounted_paths(app)
