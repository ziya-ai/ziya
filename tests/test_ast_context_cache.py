"""generate_ast_context is built once per index, not once per caller.

GET /api/ast/status is polled and calls get_ast_token_count(), which asked
for the whole context each time.  Stall reports of 2026-12-04 show six
worker threads rebuilding it at once while the event loop waited.
"""
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from app.utils.ast_parser.ziya_ast_enhancer import ZiyaASTEnhancer


@pytest.fixture
def enhancer():
    enh = ZiyaASTEnhancer(ast_resolution="medium")
    enh.ast_cache = {"/proj/a.py": object(), "/proj/b.py": object()}
    enh.project_ast = SimpleNamespace(nodes={1: 1})
    enh.builds = []

    def symbols(ast):
        enh.builds.append(ast)
        return ["def f()"]

    enh._extract_key_symbols = symbols
    enh._extract_dependencies = lambda ast: []
    return enh


def test_second_call_reuses_the_first_build(enhancer):
    first = enhancer.generate_ast_context()
    assert "def f()" in first and "a.py" in first      # the build ran
    assert len(enhancer.builds) == 2                   # one visit per file
    assert enhancer.generate_ast_context() is first
    assert len(enhancer.builds) == 2


def test_a_new_index_or_file_count_rebuilds(enhancer):
    enhancer.generate_ast_context()
    enhancer.project_ast = SimpleNamespace(nodes={1: 1})   # what an index pass does
    enhancer.generate_ast_context()
    assert len(enhancer.builds) == 4
    enhancer.ast_cache["/proj/c.py"] = object()
    assert "c.py" in enhancer.generate_ast_context()
    assert len(enhancer.builds) == 7


def test_each_resolution_has_its_own_entry(enhancer):
    medium = enhancer.generate_ast_context()
    other = next(k for k in enhancer.resolution_settings if k not in ("disabled", "medium"))
    enhancer.ast_resolution = other
    enhancer.generate_ast_context()
    assert len(enhancer.builds) == 4
    enhancer.ast_resolution = "medium"
    assert enhancer.generate_ast_context() is medium
    assert len(enhancer.builds) == 4


def test_concurrent_callers_share_one_build(enhancer):
    results = []
    threads = [threading.Thread(target=lambda: results.append(enhancer.generate_ast_context()))
               for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(results) == 6 and len(set(map(id, results))) == 1
    assert len(enhancer.builds) == 2


def test_status_route_token_count_does_not_rebuild(enhancer):
    from app.utils.ast_parser import integration
    with patch.object(integration, "get_current_enhancer", return_value=enhancer):
        counts = [integration.get_ast_token_count() for _ in range(3)]
    assert counts[0] > 0 and len(set(counts)) == 1
    assert len(enhancer.builds) == 2
