"""Stall reports of 2026-12-06 (post16 build): the loop created a Bedrock
client inline on region failover, and 17 AST status polls waited on the
context lock behind one rebuild during indexing."""
import inspect
import threading

import pytest


def test_region_failover_creates_its_client_off_the_loop():
    from app.providers import bedrock as bm
    src = inspect.getsource(bm.BedrockProvider.stream_response)
    assert "= self._region_router.get_client_for_region(" not in src
    assert "self._region_router.get_client_for_region, alt_endpoint.region)" in src


def _project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    for n in range(3):
        (root / f"m{n}.py").write_text(f"def f{n}(a):\n    return a\n\nclass C{n}:\n    pass\n")
    return str(root)


@pytest.fixture
def enhancer(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    from app.utils.ast_parser.ziya_ast_enhancer import ZiyaASTEnhancer
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e.process_codebase(_project(tmp_path), [], 5)
    return e


def test_a_poll_does_not_wait_for_a_build_in_progress(enhancer):
    full = enhancer.token_count()
    assert full and full == len(enhancer.generate_ast_context()) // 4   # control
    enhancer._context_anchor = None                     # the index changed
    enhancer._context_lock.acquire()                    # another thread is building
    try:
        built = []
        enhancer._build_ast_context = lambda r: built.append(r) or "x"
        out = []
        t = threading.Thread(target=lambda: out.append(enhancer.token_count(block=False)))
        t.start()
        t.join(2)
        assert not t.is_alive(), "the poll waited on the lock"
        assert out == [full] and built == []            # the last known count
    finally:
        enhancer._context_lock.release()


def test_a_poll_does_not_rebuild_while_indexing(enhancer):
    full = enhancer.token_count()
    enhancer._context_anchor = None
    enhancer._indexing = True
    built = []
    enhancer._build_ast_context = lambda r: built.append(r) or "y" * 40
    assert enhancer.token_count(block=False) == full and built == []
    enhancer._indexing = False
    assert enhancer.token_count(block=False) == 10 and built == ["medium"]   # rebuilt once indexed


def test_no_count_known_yet_is_reported_as_pending(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes import ast_routes
    monkeypatch.setattr(ast_routes, "get_ast_token_count", lambda block=True: None)
    app = FastAPI()
    app.include_router(ast_routes.router)
    body = TestClient(app).get("/api/ast/status").json()
    assert body["token_count"] == 0 and body["token_count_pending"] is True
