"""Hydrating the AST index does not run a full collection per quarter of growth.

Stall reports of 2026-12-21: the thread hydrating the AST index
(``_hydrate_from_cache -> UnifiedAST.from_compact``) ran generation-2
collections of 3,841, 4,489 and 5,825 ms, 37 s apart in total.  Each holds
the GIL from start to end, and in each report no ``to_thread`` job had
started for 5 to 7 s.  CPython collects the oldest generation whenever the
objects promoted since the last such collection reach a quarter of the
heap, so a load that multiplies the heap runs a series of them.

``app/utils/gc_bulk_load.py`` holds those collections off for the load.
The tests count collections with ``gc.callbacks``, as the stall watchdog
does.
"""
import gc
import sys
import threading

import pytest

import app.utils.ast_parser.ziya_ast_enhancer as Z
from app.utils import gc_bulk_load
from app.utils.ast_parser.disk_cache import iter_cache, load_cache
from app.utils.ast_parser.unified_ast import UnifiedAST
from app.utils.ast_parser.ziya_ast_enhancer import ZiyaASTEnhancer

# The collector this is about.  3.14.0 to 3.14.4 shipped an incremental one
# that ignores the third threshold; 3.14.5 went back to the generational.
generational = pytest.mark.skipif((3, 14, 0) <= sys.version_info[:3] < (3, 14, 5),
                                  reason="3.14.0-3.14.4 have no oldest-generation threshold")


@pytest.fixture(autouse=True)
def _thresholds_restored():
    before = gc.get_threshold()
    yield
    assert not gc_bulk_load.active()
    assert gc.get_threshold() == before, "a test left the collector's thresholds changed"


class _Collections:
    """Generations collected while installed."""

    def __init__(self):
        self.generations = []

    def __call__(self, phase, info):
        if phase == "start":
            self.generations.append(info["generation"])

    def __enter__(self):
        gc.callbacks.append(self)
        return self

    def __exit__(self, *exc):
        gc.callbacks.remove(self)


def _load_size():
    """How many tracked objects more than double a quarter of the heap, as
    a large index load does.  Collects first, so the oldest generation's
    size is the heap as it is now."""
    gc.collect()
    return len(gc.get_objects()) // 2 + 300_000


def _grow_heap(n):
    return [[] for _ in range(n)]


# ── the mechanism, and that the block removes it ────────────────────────

@generational
def test_growing_the_heap_runs_full_collections():
    """Control: without the block this load collects the oldest generation."""
    n = _load_size()
    with _Collections() as seen:
        kept = _grow_heap(n)
    assert kept and 2 in seen.generations


@generational
def test_inside_the_block_only_the_young_generations_are_collected():
    n = _load_size()
    with _Collections() as seen:
        with gc_bulk_load.bulk_load():
            kept = _grow_heap(n)
            inside = list(seen.generations)
    assert kept
    assert 2 not in inside
    assert 0 in inside and 1 in inside             # the collector still ran


# ── thresholds: set, nested, shared between threads, restored ───────────

def test_the_thresholds_are_restored_and_the_young_ones_untouched():
    before = gc.get_threshold()
    with gc_bulk_load.bulk_load():
        during = gc.get_threshold()
        assert gc_bulk_load.active()
        assert during[:2] == before[:2]
        assert during[2] == gc_bulk_load.NO_FULL_COLLECTION
        with gc_bulk_load.bulk_load():             # nested
            assert gc.get_threshold() == during
        assert gc.get_threshold() == during        # the inner exit restored nothing
    assert gc.get_threshold() == before and not gc_bulk_load.active()


def test_an_exception_in_the_block_restores_them():
    before = gc.get_threshold()
    with pytest.raises(RuntimeError):
        with gc_bulk_load.bulk_load():
            raise RuntimeError("load failed")
    assert gc.get_threshold() == before


def test_two_threads_loading_at_once_restore_when_the_last_one_ends():
    before = gc.get_threshold()
    entered, leave = threading.Event(), threading.Event()

    def other():
        with gc_bulk_load.bulk_load():
            entered.set()
            leave.wait(10)

    t = threading.Thread(target=other)
    with gc_bulk_load.bulk_load():
        t.start()
        assert entered.wait(10)
    # This thread is done; the other is still loading.
    assert gc_bulk_load.active()
    assert gc.get_threshold()[2] == gc_bulk_load.NO_FULL_COLLECTION
    leave.set()
    t.join(10)
    assert gc.get_threshold() == before


# ── the seam: both index loads run inside the block ─────────────────────

@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    src = tmp_path / "proj"
    src.mkdir()
    (src / "a.py").write_text("def alpha():\n    return 1\n")
    (src / "b.py").write_text("def beta():\n    return 2\n")
    ZiyaASTEnhancer(ast_resolution="medium")._process_directory(
        str(src), lambda p: False, 15)             # writes the disk cache
    return src


@pytest.fixture
def builds(monkeypatch):
    """Whether each per-file AST was built inside the block."""
    seen, real = [], UnifiedAST.from_compact.__func__
    monkeypatch.setattr(UnifiedAST, "from_compact", classmethod(
        lambda cls, data: (seen.append(gc_bulk_load.active()), real(cls, data))[1]))
    return seen


def test_hydrating_from_the_cache_is_a_bulk_load(project, builds):
    e = ZiyaASTEnhancer(ast_resolution="medium")
    assert e._hydrate_from_cache(iter_cache(str(project))) == 2
    assert builds == [True, True]
    assert not gc_bulk_load.active()
    assert {n.name for n in e.project_ast.nodes.values()} >= {"alpha", "beta"}


def test_the_query_engine_is_built_inside_it_too(project, monkeypatch):
    seen, real = [], Z.ASTQueryEngine
    monkeypatch.setattr(Z, "ASTQueryEngine",
                        lambda ast: (seen.append(gc_bulk_load.active()), real(ast))[1])
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e._hydrate_from_cache(load_cache(str(project)))
    assert seen == [True]


def test_an_empty_cache_leaves_nothing_changed(project):
    e = ZiyaASTEnhancer(ast_resolution="medium")
    assert e._hydrate_from_cache(iter(())) == 0    # the early return inside the block
    assert not gc_bulk_load.active()


def test_loading_what_the_index_worker_wrote_is_a_bulk_load(project, builds):
    """A first index has no cache to hydrate from: every file arrives here."""
    e = ZiyaASTEnhancer(ast_resolution="medium")
    assert e._load_changes_from_cache(str(project)) == 2
    assert builds == [True, True]
    assert not gc_bulk_load.active()
    assert set(e.ast_cache) == {str(project / "a.py"), str(project / "b.py")}
    assert "project" in e.query_engines
