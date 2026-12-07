"""AST indexing parses in a child process (app/utils/ast_parser/index_worker.py),
off the server's GIL; the server loads what changed from the disk cache."""
import os

import pytest

from app.utils.ast_parser import disk_cache, index_worker, integration
from app.utils.ast_parser.ziya_ast_enhancer import ZiyaASTEnhancer


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv(index_worker.IN_PROCESS_ENV, raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    (root / "a.py").write_text("def alpha(x):\n    return x\n")
    (root / "b.py").write_text("class Beta:\n    pass\n")
    return root


@pytest.fixture
def no_parsing_here(monkeypatch):
    from app.utils.ast_parser.python_parser import PythonASTParser

    def fail(*_a, **_k):
        raise AssertionError("parsed in the server process")

    monkeypatch.setattr(PythonASTParser, "parse", fail)


def _names(e, path):
    return {n.name for n in e.ast_cache[str(path)].nodes.values()}


def test_the_index_is_parsed_in_a_child_and_loaded_here(project, no_parsing_here):
    e = ZiyaASTEnhancer(ast_resolution="medium")
    result = e.index_codebase(str(project), [], 5)
    assert result["files_processed"] == 2
    assert "alpha" in _names(e, project / "a.py") and "Beta" in _names(e, project / "b.py")
    assert "alpha" in result["ast_context"]
    assert e.query_engines["project"] is not None


def test_a_reindex_loads_changed_files_and_drops_removed_ones(project, no_parsing_here):
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e.index_codebase(str(project), [], 5)
    (project / "a.py").write_text("def gamma_function(y, z):\n    return y\n")
    st = os.stat(project / "a.py")
    os.utime(project / "a.py", (st.st_atime, st.st_mtime + 5))
    (project / "b.py").unlink()
    result = e.index_codebase(str(project), [], 5)
    assert result["files_processed"] == 1
    assert "gamma_function" in _names(e, project / "a.py")
    assert str(project / "b.py") not in e.ast_cache


def test_an_unchanged_reindex_reads_no_cache_here(project, monkeypatch):
    e = ZiyaASTEnhancer(ast_resolution="medium")
    e.index_codebase(str(project), [], 5)
    reads = []
    real = disk_cache.iter_cache
    monkeypatch.setattr(disk_cache, "iter_cache", lambda root: (reads.append(root), real(root))[1])
    assert e.index_codebase(str(project), [], 5)["files_processed"] == 2   # control
    assert reads == []


def test_a_failed_worker_falls_back_to_this_process(project, monkeypatch):
    def broken(*_a, **_k):
        raise index_worker.IndexWorkerError("worker exited 1")

    monkeypatch.setattr(index_worker, "run_index_subprocess", broken)
    e = ZiyaASTEnhancer(ast_resolution="medium")
    assert e.index_codebase(str(project), [], 5)["files_processed"] == 2
    assert "alpha" in _names(e, project / "a.py")


def test_in_process_on_request(project, monkeypatch):
    monkeypatch.setenv(index_worker.IN_PROCESS_ENV, "1")
    monkeypatch.setattr(index_worker, "run_index_subprocess",
                        lambda *a, **k: pytest.fail("started a worker"))
    e = ZiyaASTEnhancer(ast_resolution="medium")
    assert e.index_codebase(str(project), [], 5)["files_processed"] == 2


def test_the_worker_reports_progress(project):
    seen = []
    out = index_worker.run_index_subprocess(str(project), 5, "medium",
                                            on_progress=lambda *p: seen.append(p))
    assert out["files_processed"] == 2 and not out["skipped"]
    assert seen and seen[-1] == (2, 2, 100)


def test_initialize_uses_the_worker_path(project, monkeypatch):
    monkeypatch.setattr(integration, "_initialized_projects", set())
    monkeypatch.setattr(integration, "_indexing_in_progress", set())
    monkeypatch.setattr(integration, "_enhancers", {})
    called = []

    def fake(self, codebase_dir, ignored, max_depth):
        called.append(codebase_dir)
        return {"files_processed": 2}

    monkeypatch.setattr(ZiyaASTEnhancer, "index_codebase", fake)
    monkeypatch.setattr(ZiyaASTEnhancer, "process_codebase",
                        lambda *a, **k: pytest.fail("indexed in process"))
    result = integration.initialize_ast_capabilities(str(project))
    assert called == [str(project)] and result["files_processed"] == 2


def test_a_failed_save_leaves_the_previous_cache_whole(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    root = str(tmp_path / "p")
    good = {"/x/a.py": {"mtime": 1.0, "size": 1, "ast": {}}}
    disk_cache.save_cache(root, good)

    class Breaks(dict):
        def items(self):
            yield "/x/b.py", {"mtime": 2.0, "size": 2, "ast": {}}
            raise RuntimeError("cut short")

    disk_cache.save_cache(root, Breaks(x=1))
    assert disk_cache.load_cache(root) == good
    path = disk_cache._cache_path(root)
    assert not [p for p in os.listdir(path.parent) if p.endswith(".tmp")]
