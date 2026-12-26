"""A syntax error the file already had is not blamed on the patch
(app/utils/diff_utils/language_handlers/python.py, PythonHandler.verify_changes).

The pipeline rolls a fuzzy-placed diff back when the result does not parse
(pipeline_manager._run_language_validation).  The Python handler looked only
at the result, so a file that did not parse BEFORE the diff could never take
one: found on diff case ``multihunk2``, a TypeScript file stored as test.py
whose first line is the error, before and after.  The C++, Rust and
TypeScript handlers already excuse pre-existing breakage.
"""
import pytest

from app.utils.diff_utils.language_handlers.python import PythonHandler
from app.utils.diff_utils.pipeline import apply_diff_pipeline

NOT_PYTHON = "import * as d3 from 'd3';\n\nconst a = 1;\nconst b = 2;\n"


@pytest.fixture(autouse=True)
def _codebase(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    monkeypatch.delenv("ZIYA_FORCE_DRY_RUN", raising=False)


def test_the_same_error_before_and_after_is_accepted():
    patched = NOT_PYTHON.replace("const b = 2;", "const b = 3;")
    assert PythonHandler.verify_changes(NOT_PYTHON, patched, "x.py") == (True, None)


def test_the_error_may_move_when_lines_are_added_above_it():
    broken = "x = 1\ndef f(:\n    pass\n"
    assert PythonHandler.verify_changes(broken, "# header\n" + broken, "x.py") == (True, None)


def test_an_error_the_patch_introduces_is_still_refused():
    ok, err = PythonHandler.verify_changes("x = 1\n", "x = (1\n", "x.py")
    assert ok is False and "Syntax error" in err


def test_a_different_error_in_an_already_broken_file_is_still_refused():
    # The original fails on line 2; the patched file fails earlier, on a line
    # the patch wrote.  That one is the patch's.
    broken = "x = 1\ndef f(:\n    pass\n"
    ok, err = PythonHandler.verify_changes(broken, "y = (]\n" + broken, "x.py")
    assert ok is False and err


def test_a_fuzzy_placed_diff_is_written_to_a_file_that_never_parsed(tmp_path):
    """The seam: the pipeline's rollback asks the handler.  The context line
    has a leading space the file lacks, so patch and git apply refuse it and
    the difflib stage places the hunk (the only path that rolls back)."""
    f = tmp_path / "chart.py"
    f.write_text(NOT_PYTHON)
    diff = ("diff --git a/chart.py b/chart.py\n--- a/chart.py\n+++ b/chart.py\n"
            "@@ -3,2 +3,2 @@\n"
            "  const a = 1;\n"
            "-const b = 2;\n"
            "+const b = 3;\n")
    result = apply_diff_pipeline(diff, str(f))
    assert result.get("status") == "success", result
    assert f.read_text() == NOT_PYTHON.replace("const b = 2;", "const b = 3;")


def test_a_fuzzy_placed_diff_that_breaks_a_valid_file_is_still_rolled_back(tmp_path):
    original = "def add(a, b):\n    return a + b\n"
    f = tmp_path / "ok.py"
    f.write_text(original)
    diff = ("diff --git a/ok.py b/ok.py\n--- a/ok.py\n+++ b/ok.py\n@@ -1,2 +1,2 @@\n"
            "  def add(a, b):\n-    return a + b\n+    return (a + b\n")
    result = apply_diff_pipeline(diff, str(f))
    assert result.get("status") == "error" and f.read_text() == original
