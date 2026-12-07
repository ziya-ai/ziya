"""Third stall report of 2026-12-06: the loop waited for the GIL behind
several Python-bound threads (process CPU 4.6 s in 5 s).  Two of them did
work they did not need, and one of those left the AST context disabled.
"""
import os
import sys
import time
from pathlib import Path

import pytest

from app.utils import background_pace as bp


def _project(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    for n in range(3):
        (root / f"m{n}.py").write_text(
            f"import os\n\ndef f{n}(a: int) -> int:\n    return a\n\nclass C{n}:\n    def g(self):\n        pass\n")
    return str(root)


@pytest.fixture
def enhancer(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    from app.utils.ast_parser.ziya_ast_enhancer import ZiyaASTEnhancer
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e.process_codebase(_project(tmp_path), [], 5)
    return e


def test_resolution_estimates_leave_the_resolution_and_context_alone(enhancer):
    before = enhancer.generate_ast_context()
    assert before                                       # control: there is a context
    estimates = enhancer.calculate_resolution_estimates()
    assert enhancer.ast_resolution == "medium"
    assert enhancer.generate_ast_context() == before
    assert estimates["disabled"]["token_count"] == 0
    assert estimates["comprehensive"]["context_length"] >= estimates["minimal"]["context_length"] > 0
    assert estimates["medium"]["context_length"] == len(before)


def test_the_memory_directive_counts_without_building_memories(monkeypatch):
    import app.mcp.builtin_tools as bt
    import app.storage.memory as mem
    from app.memory.prompt import get_memory_activation_directive

    class Store:
        def count(self):
            return {"total": 3, "by_layer": {}, "by_status": {"active": 2, "archived": 1}}

        def list_memories(self, **_kw):
            raise AssertionError("validated every memory to count them")

    monkeypatch.setattr(bt, "is_builtin_category_enabled", lambda c: True)
    monkeypatch.setattr(mem, "get_memory_storage", lambda: Store())
    assert get_memory_activation_directive().startswith("IMPORTANT: You have persistent memory")


def test_checkpoint_pauses_only_a_paced_thread_that_has_worked(monkeypatch):
    seen = []
    monkeypatch.setattr(bp, "_sleep", seen.append)
    bp.checkpoint()                                     # unpaced: nothing
    with bp.paced():
        bp.checkpoint()                                 # no work yet
        end = time.perf_counter() + 0.02
        while time.perf_counter() < end:
            pass
        bp.checkpoint()
        bp.checkpoint()                                 # nothing since the pause
    assert len(seen) == 1 and 0.005 <= seen[0] <= bp.MAX_PAUSE_S


def test_ast_indexing_is_paced_per_file_and_per_cache_entry(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(bp, "MIN_PARSE_S", 0.0)
    seen = []
    monkeypatch.setattr(bp, "_sleep", lambda s: seen.append(
        Path(sys._getframe(2).f_code.co_filename).name))
    from app.utils.ast_parser.ziya_ast_enhancer import ZiyaASTEnhancer
    e = ZiyaASTEnhancer(ast_resolution="medium")
    with bp.paced():
        e.process_codebase(_project(tmp_path), [], 5)
    assert {"ziya_ast_enhancer.py", "disk_cache.py"} <= set(seen), seen
    # The indexing thread enters paced().
    src = (Path(bp.__file__).parents[1] / "middleware" / "project_context.py").read_text()
    body = src[src.index("def _index_and_update_status"):]
    assert body.index("with paced():") < body.index("initialize_ast_capabilities(")
