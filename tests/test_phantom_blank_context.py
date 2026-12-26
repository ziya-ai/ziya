"""A hunk with a blank context line the file does not have.

Models emit a whitespace-only context line that is not in the file.  The
hunk's old side is then one line longer than the text it describes.  When
the hunk spans the whole file there is no window of that length to compare
against, so no position was ever scored and the diff failed with "all hunks
failed" (diff case list_gemini_models_rest_api).

app/utils/diff_utils/application/phantom_context.py leaves such lines out
of the match; the new side is applied as written.
"""
import os

import pytest

from app.utils.code_util import use_git_to_apply_code_diff
from app.utils.diff_utils.application.phantom_context import reconcile_phantom_blank_context
from app.utils.diff_utils.parsing.diff_parser import parse_unified_diff_exact_plus
from app.utils.diff_utils.validation.validators import normalize_line_for_comparison

ORIGINAL = """import os

def greet(name):
    print("hello", name)
    return name

greet("world")
"""

# The context line "    " after the removed block is not in the file: the old
# side is 8 lines, the file 7.  The header miscounts too, as models do.
DIFF = """diff --git a/greet.py b/greet.py
--- a/greet.py
+++ b/greet.py
@@ -1,7 +1,6 @@
 import os
+import sys
 
 def greet(name):
-    print("hello", name)
-    return name
+    sys.stdout.write("hello " + name)
+    return name.upper()
     
 
-greet("world")
+greet("there")
"""

EXPECTED = """import os
import sys

def greet(name):
    sys.stdout.write("hello " + name)
    return name.upper()
    

greet("there")
"""


def _apply(tmp_path, monkeypatch, original, diff, name="greet.py"):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    target = tmp_path / name
    target.write_text(original, encoding="utf-8")
    use_git_to_apply_code_diff(diff, str(target))
    return target.read_text(encoding="utf-8")


def _hunk(diff, path="greet.py"):
    (h,) = list(parse_unified_diff_exact_plus(diff, path))
    return h


def test_a_hunk_spanning_the_file_with_a_phantom_blank_context_line_is_applied(tmp_path, monkeypatch):
    assert _apply(tmp_path, monkeypatch, ORIGINAL, DIFF) == EXPECTED


def test_the_same_hunk_inside_a_longer_file_is_applied_in_place(tmp_path, monkeypatch):
    head = "".join(f"# line {i}\n" for i in range(40))
    tail = "".join(f"# tail {i}\n" for i in range(40))
    diff = DIFF.replace("@@ -1,7 +1,6 @@", "@@ -41,7 +41,6 @@")
    got = _apply(tmp_path, monkeypatch, head + ORIGINAL + tail, diff)
    assert got == head + EXPECTED + tail


def test_reconcile_drops_the_phantom_line_from_the_old_side_and_keeps_it_on_the_new():
    h = _hunk(DIFF)
    file_lines = ORIGINAL.splitlines(keepends=True)
    assert len(h['old_block']) == len(file_lines) + 1          # the premise
    new_lines = list(h['new_lines'])
    pos = reconcile_phantom_blank_context(h, file_lines, 0, normalize_line_for_comparison)
    assert pos == 0
    assert h['phantom_context_dropped'] == 1
    assert [normalize_line_for_comparison(l) for l in h['old_block']] == \
        [normalize_line_for_comparison(l) for l in file_lines]
    assert h['new_lines'] == new_lines
    # The phantom line is now an addition; the real blank after it is context.
    flags = dict(zip(range(len(new_lines)), h['new_lines_is_addition']))
    idx = new_lines.index("    ")
    assert flags[idx] is True and flags[idx + 1] is False


def test_reconcile_leaves_a_hunk_that_matches_as_written_alone():
    diff = DIFF.replace("     \n \n", " \n")
    h = _hunk(diff)
    before = (list(h['old_block']), list(h['new_lines_is_addition']))
    assert reconcile_phantom_blank_context(
        h, ORIGINAL.splitlines(keepends=True), 0, normalize_line_for_comparison) is None
    assert (h['old_block'], h['new_lines_is_addition']) == before


@pytest.mark.parametrize("old, new", [
    # A context line with content that the file lacks.
    (' def greet(name):\n', ' def greet(name):\n def other():\n'),
    # Removed blank lines that the file lacks.
    ('     \n \n', '-    \n-\n'),
])
def test_reconcile_refuses_anything_but_a_blank_context_line(old, new):
    h = _hunk(DIFF.replace(old, new, 1))
    before = list(h['old_block'])
    assert reconcile_phantom_blank_context(
        h, ORIGINAL.splitlines(keepends=True), 0, normalize_line_for_comparison) is None
    assert h['old_block'] == before


def test_reconcile_refuses_an_ambiguous_place_that_is_not_the_headers():
    block = "x = 1\ny = 2\n"
    file_lines = (block + "# sep\n" + block + "# sep\n" + block).splitlines(keepends=True)
    diff = ("diff --git a/v.py b/v.py\n--- a/v.py\n+++ b/v.py\n@@ -2,3 +2,3 @@\n"
            " x = 1\n \n-y = 2\n+y = 3\n")
    h = _hunk(diff, "v.py")
    assert reconcile_phantom_blank_context(h, file_lines, 1, normalize_line_for_comparison) is None
    # At the header's own position it is taken.
    h = _hunk(diff, "v.py")
    assert reconcile_phantom_blank_context(h, file_lines, 3, normalize_line_for_comparison) == 3


# A phantom blank line that is not next to an added line is context the file
# never had.  Context does not change a file, so it is not inserted
# (diff case custom_bedrock_log_level_change,
# tests/test_diff_apply_context_loss.py).
LEADING = """diff --git a/greet.py b/greet.py
--- a/greet.py
+++ b/greet.py
@@ -3,4 +3,4 @@
 
 def greet(name):
 
-    print("hello", name)
+    print("hi", name)
     return name
"""


def test_a_phantom_blank_line_away_from_the_additions_is_not_inserted(tmp_path, monkeypatch):
    got = _apply(tmp_path, monkeypatch, ORIGINAL, LEADING)
    assert got == ORIGINAL.replace('"hello"', '"hi"')


def test_reconcile_takes_that_line_off_both_sides():
    h = _hunk(LEADING)
    n_new = len(h['new_lines'])
    added = list(h['added_lines'])
    pos = reconcile_phantom_blank_context(
        h, ORIGINAL.splitlines(keepends=True), 2, normalize_line_for_comparison)
    assert pos == 1
    assert h['old_block'] == ['', 'def greet(name):', '    print("hello", name)', '    return name']
    assert len(h['new_lines']) == n_new - 1
    assert h['new_lines_is_addition'] == [False, False, True, False]
    assert h['added_lines'] == added


def test_the_line_next_to_an_addition_joins_the_added_lines():
    h = _hunk(DIFF)
    reconcile_phantom_blank_context(
        h, ORIGINAL.splitlines(keepends=True), 0, normalize_line_for_comparison)
    assert h['added_lines'] == [l for l, a in zip(h['new_lines'], h['new_lines_is_addition']) if a]
    assert "    " in h['added_lines']
