"""The AST index is frozen out of full collections and bounded by the file cap.

Reported 2026-12-22 from a loaded host: generation-2 collections of 10 to
16 s, 25 of them in one session (231 s), each stopping the whole server.
Conversations took minutes to open, and timed-out requests were blamed on
their handlers.  Of the server's 72 M objects, 66 M were the code index of
one project folder, 99,572 files, although ZIYA_AST_FILE_CAP is 50,000.

What must hold:
  * after an index load the index is in the permanent generation, so a
    full collection does not visit it;
  * a block that raised does not freeze, and nested blocks freeze once;
  * an evicted enhancer is freed although it was frozen (its engine map
    refers back to it);
  * a capped walk leaves at most the cap in the index; a deadline-cut walk
    still keeps what it did not reach, up to the cap;
  * the stall report says how much is frozen.
"""
import gc
import weakref

import pytest

import app.utils.ast_parser.integration as integration
from app.utils import gc_bulk_load
from app.utils.ast_parser.disk_cache import iter_cache
from app.utils.ast_parser.ziya_ast_enhancer import ZiyaASTEnhancer
from app.utils.stall_watchdog import GcPauses, describe_collector


def test_the_collector_line_says_what_full_collections_freed():
    """Stall log of 2026-12-25: 332 full collections of 3-9 s each, and no
    way to tell whether they freed anything (whether a freeze was safe)."""
    import gc as _gc
    pauses = GcPauses()
    _gc.callbacks.append(pauses)
    try:
        class _Node:
            pass
        for _ in range(50):
            a, b = _Node(), _Node()
            a.other, b.other = b, a            # a cycle only the collector frees
        del a, b
        _gc.collect()
    finally:
        _gc.callbacks.remove(pauses)
    assert pauses.full_count >= 1
    assert pauses.full_collected >= 100
    line = describe_collector(pauses)
    assert f"freed {pauses.last_full_collected:,} objects" in line
    assert f"{pauses.full_collected:,} objects freed by all of them" in line
    assert "freed" not in describe_collector(GcPauses())

needs_freeze = pytest.mark.skipif(not hasattr(gc, "freeze"), reason="no gc.freeze")


@pytest.fixture(autouse=True)
def _unfrozen():
    gc.unfreeze() if hasattr(gc, "unfreeze") else None
    yield
    gc.unfreeze() if hasattr(gc, "unfreeze") else None
    assert not gc_bulk_load.active()


def _write(src, n):
    for i in range(n):
        (src / f"m{i}.py").write_text(f"def f{i}():\n    return {i}\n")


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    src = tmp_path / "proj"
    src.mkdir()
    _write(src, 6)
    ZiyaASTEnhancer(ast_resolution="medium")._process_directory(
        str(src), lambda p: False, 15)              # writes the disk cache
    gc.unfreeze()                                    # that pass froze too
    return src


# ── freezing ──────────────────────────────────────────────────────────────

@needs_freeze
def test_an_index_load_freezes_the_index(project):
    assert gc.get_freeze_count() == 0               # control
    e = ZiyaASTEnhancer(ast_resolution="medium")
    assert e._hydrate_from_cache(iter_cache(str(project))) == 6
    assert gc.get_freeze_count() > 0
    node = next(iter(e.project_ast.nodes.values()))
    assert not any(node is o for o in gc.get_objects()), "a frozen object is not visited"


@needs_freeze
def test_loading_the_worker_output_freezes_too(project):
    e = ZiyaASTEnhancer(ast_resolution="medium")
    assert e._load_changes_from_cache(str(project)) == 6
    assert gc.get_freeze_count() > 0


@needs_freeze
def test_a_plain_bulk_load_or_a_failed_one_does_not_freeze():
    with gc_bulk_load.bulk_load():
        pass
    assert gc.get_freeze_count() == 0
    with pytest.raises(RuntimeError):
        with gc_bulk_load.bulk_load(freeze=True):
            raise RuntimeError("load failed")
    assert gc.get_freeze_count() == 0


@needs_freeze
def test_nested_blocks_freeze_once_when_the_last_leaves():
    with gc_bulk_load.bulk_load():
        with gc_bulk_load.bulk_load(freeze=True):
            pass
        assert gc.get_freeze_count() == 0, "not while a block is still loading"
    assert gc.get_freeze_count() > 0


@needs_freeze
def test_a_frozen_evicted_enhancer_is_freed(project, monkeypatch):
    monkeypatch.setattr(integration, "_MAX_ENHANCER_INSTANCES", 1)
    monkeypatch.setattr(integration, "check_dependencies", lambda: True)
    monkeypatch.setattr(integration, "_enhancers", {})
    monkeypatch.setattr(integration, "_initialized_projects", set())
    monkeypatch.setattr(integration, "_indexing_in_progress", set())
    monkeypatch.setenv("ZIYA_AST_INDEX_IN_PROCESS", "1")
    assert integration.initialize_ast_capabilities(str(project))["initialized"]
    first = integration._enhancers[str(project)]
    probe = weakref.ref(next(iter(first.ast_cache.values())))       # one file's AST
    gone = weakref.ref(first)
    del first
    assert gc.get_freeze_count() > 0 and probe() is not None     # control: frozen, alive
    other = project.parent / "other"
    other.mkdir()
    _write(other, 1)
    assert integration.initialize_ast_capabilities(str(other))["initialized"]
    assert str(project) not in integration._enhancers               # evicted
    assert probe() is None, "the evicted index was not freed"
    # The emptied enhancer itself is a small frozen cycle: what remains.
    assert gone() is None or not gone().ast_cache


# ── the file cap bounds the index ─────────────────────────────────────────

def test_a_capped_walk_leaves_at_most_the_cap(project, monkeypatch):
    _write(project, 20)                              # 20 files now
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e._process_directory(str(project), lambda p: False, 15)
    assert len(e.ast_cache) == 20                    # control: uncapped
    monkeypatch.setenv("ZIYA_AST_FILE_CAP", "5")
    e._process_directory(str(project), lambda p: False, 15)
    assert len(e.ast_cache) == 5


def test_a_capped_walk_after_hydration_drops_the_rest(project, monkeypatch):
    monkeypatch.setenv("ZIYA_AST_FILE_CAP", "4")
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e._process_directory(str(project), lambda p: False, 15)   # hydrates 6, walk finds 4
    assert len(e.ast_cache) == 4
    assert len(e.project_ast.nodes) < sum(1 for _ in iter_cache(str(project))) * 100


def test_a_deadline_cut_walk_keeps_hydrated_entries_up_to_the_cap(project, monkeypatch):
    monkeypatch.setenv("ZIYA_AST_TIMEOUT", "-1")
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e._process_directory(str(project), lambda p: False, 15)
    assert len(e.ast_cache) == 6                     # nothing reached, nothing dropped
    monkeypatch.setenv("ZIYA_AST_FILE_CAP", "2")
    e._process_directory(str(project), lambda p: False, 15)
    assert len(e.ast_cache) == 2


# ── the report ────────────────────────────────────────────────────────────

@needs_freeze
def test_the_stall_report_says_how_much_is_frozen():
    assert "frozen" not in describe_collector(GcPauses())
    keep = [[] for _ in range(200_000)]
    gc.freeze()
    assert keep and "M objects frozen" in describe_collector(GcPauses())
