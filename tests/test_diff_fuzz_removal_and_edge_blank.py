"""A hunk whose old side leaves out a blank line of the file.

    -# comment            file:  # comment
     def f():                    <blank>
                                 def f():

Two defects met on this shape (tests/diff_test_cases/multi_chunk_changes):

* The BSD ``patch`` macOS ships applies such a hunk "with fuzz 1" by ignoring
  the hunk's first line, a removal, and deleting whatever file line sits
  there: the blank line went, the comment stayed, and the stage reported
  success (app/utils/diff_utils/application/patch_fuzz_guard.py).
* The difflib stage's structure-aware rebuild bailed because the removal is
  not directly above its anchor, and the caller then put every added line of
  the hunk at the first removal (``_apply_changes_by_structure``).
"""
import os

import pytest

from app.utils.diff_utils.application.patch_apply import _apply_changes_by_structure
from app.utils.diff_utils.application.patch_fuzz_guard import old_sides, unverified_fuzz_removals
from app.utils.diff_utils.parsing.diff_parser import parse_unified_diff_exact_plus
from app.utils.diff_utils.pipeline.pipeline_manager import apply_diff_pipeline

ORIGINAL = '''# Settings for the widget
\ndef section_1():
    """Section 1"""
    line_1 = "ONE"
    line_2 = "TWO"
    line_3 = "THREE"
    return locals()

def section_2():
    """Section 2"""
    return 2
'''

# Old side: 7 lines (the blank line 2 of the file is left out).
DIFF = '''diff --git a/widget.py b/widget.py
--- a/widget.py
+++ b/widget.py
@@ -1,7 +1,10 @@
-# Settings for the widget
+# Settings for the widget, revised
+# Second header line
+
 def section_1():
     """Section 1"""
     line_1 = "ONE"
-    line_2 = "TWO"
-    line_3 = "THREE"
+
+    # merged
+    line_2_3 = "TWO AND THREE"
     return locals()
 
'''

EXPECTED = '''# Settings for the widget, revised
# Second header line
\ndef section_1():
    """Section 1"""
    line_1 = "ONE"
\n    # merged
    line_2_3 = "TWO AND THREE"
    return locals()

def section_2():
    """Section 2"""
    return 2
'''


def _hunk(diff):
    return list(parse_unified_diff_exact_plus(diff, "widget.py"))[0]


# -- the fuzz guard ------------------------------------------------------------------

def test_old_sides_keeps_order_and_markers():
    side, = old_sides(DIFF)
    assert [m for m, _t in side] == ['-', ' ', ' ', ' ', '-', '-', ' ', ' ']
    assert side[0] == ('-', '# Settings for the widget') and side[-1] == (' ', '')


def test_a_fuzzed_removal_that_deleted_another_line_is_reported():
    lines = ORIGINAL.splitlines()
    # What BSD patch printed for this shape: applied one line down, fuzz 1.
    status = {1: {"status": "succeeded", "position": 2, "fuzz": 1}}
    assert lines[1] == ""                       # the line it deleted for '-# Settings...'
    assert unverified_fuzz_removals(DIFF, status, lines) == [1]
    # A position outside the file names no line at all.
    assert unverified_fuzz_removals(DIFF, {1: {"status": "succeeded", "position": 0, "fuzz": 1}},
                                    lines) == [1]


def test_fuzz_that_verified_its_removal_or_touched_only_context_is_accepted():
    lines = ORIGINAL.splitlines()
    # The removal at the edge is the file line at the applied position.
    assert unverified_fuzz_removals(DIFF, {1: {"status": "succeeded", "position": 1, "fuzz": 1}},
                                    lines) == []
    # No fuzz: patch compared every line.
    assert unverified_fuzz_removals(DIFF, {1: {"status": "succeeded", "position": 2, "fuzz": 0}},
                                    lines) == []
    context_edges = DIFF.replace("-# Settings for the widget\n+# Settings for the widget, revised\n"
                                 "+# Second header line\n+\n", " # Settings for the widget\n")
    assert unverified_fuzz_removals(context_edges,
                                    {1: {"status": "succeeded", "position": 2, "fuzz": 1}}, lines) == []
    # A failed hunk is not this guard's business.
    assert unverified_fuzz_removals(DIFF, {1: {"status": "failed", "position": 2}}, lines) == []


# -- the structure rebuild -------------------------------------------------------------

def test_the_rebuild_takes_a_blank_line_the_old_side_left_out_when_the_additions_hold_one():
    original = ORIGINAL.splitlines(True)
    rebuilt = _apply_changes_by_structure(original, _hunk(DIFF), 0)
    assert rebuilt is not None
    assert "".join(rebuilt) == EXPECTED


def test_the_rebuild_still_bails_when_the_additions_do_not_account_for_the_blank_line():
    no_blank_added = DIFF.replace("+# Second header line\n+\n", "+# Second header line\n") \
                         .replace("@@ -1,7 +1,10 @@", "@@ -1,7 +1,9 @@")
    original = ORIGINAL.splitlines(True)
    assert _apply_changes_by_structure(original, _hunk(no_blank_added), 0) is None


# -- the pipeline ----------------------------------------------------------------------

@pytest.fixture
def target(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    path = tmp_path / "widget.py"
    path.write_text(ORIGINAL, encoding="utf-8")
    return path


def test_the_pipeline_removes_the_line_the_hunk_removes(target):
    result = apply_diff_pipeline(DIFF, str(target))
    got = target.read_text(encoding="utf-8")
    assert "# Settings for the widget\n" not in got        # the removed line is gone
    assert got == EXPECTED
    assert result.get("status") == "success"


def test_the_shipped_case_is_never_half_applied(tmp_path, monkeypatch):
    """multi_chunk_changes adds lines that are not valid Python, so a fuzzy
    placement of it is rolled back by language validation.  Whatever the
    outcome, the file is the original or the expected one: never the comment
    kept and the blank line deleted, reported as applied."""
    case = os.path.join(os.path.dirname(__file__), "diff_test_cases", "multi_chunk_changes")
    read = lambda name: open(os.path.join(case, name), encoding="utf-8").read()  # noqa: E731
    original, expected, diff = read("original.py"), read("expected.py"), read("changes.diff")
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    path = tmp_path / "test_diff_apply.py"
    path.write_text(original, encoding="utf-8")
    result = apply_diff_pipeline(diff, str(path))
    got = path.read_text(encoding="utf-8")
    assert got in (original, expected)
    if got == original:
        assert result.get("status") == "error" and result.get("succeeded") == []
        assert result.get("changes_written") is False
    else:
        assert result.get("status") == "success"
