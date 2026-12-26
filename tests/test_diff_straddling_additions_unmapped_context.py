"""A hunk whose additions sit at several places, with a context line the file
does not hold (diff_test_cases/MRE_special_regex_characters).

The model changed a line and wrote it as context (``except E:`` became
``except E as e:`` with no ``-``/``+``).  The hunk is at its declared position
and every other old-side line matches, so it is applied with a context
mismatch.  ``_apply_changes_by_structure`` cannot map it (one context anchor
is not in the file) and returns None.  ``apply_surgical_changes_by_content``
then went on to its flatten step: every removed line deleted and ALL added
lines inserted at the first removal, although they belong at four different
places.  The file was written that way and the apply reported success.

The flatten step is for one contiguous block of additions.  When the
additions straddle context and the structure cannot be mapped, the function
now changes nothing, and the caller's positional application places each
addition where the hunk has it.
"""
from app.utils.diff_utils.application.patch_apply import (
    _added_lines_straddle_context,
    _apply_changes_by_structure,
    apply_diff_with_difflib_hybrid_forced,
    apply_surgical_changes_by_content,
)
from app.utils.diff_utils.parsing.diff_parser import parse_unified_diff_exact_plus

ORIGINAL = """\
def check(items):
    \"\"\"
    Returns:
        Good and bad items
    \"\"\"
    good = []
    bad = []

    for item in items:
        try:
            parse(item)
            good.append(item)
        except ParseError:
            bad.append(item)

    return {
        'good': good,
        'bad': bad
    }
"""

# ' except ParseError as e:' is written as context; the file has
# 'except ParseError:'.  3 removals, 6 additions, at four places.
DIFF = """\
diff --git a/check.py b/check.py
--- a/check.py
+++ b/check.py
@@ -2,18 +2,21 @@ def check(items):
     \"\"\"
     Returns:
-        Good and bad items
+        Good and bad items and messages
     \"\"\"
     good = []
     bad = []
+    messages = {}
 
     for item in items:
         try:
             parse(item)
             good.append(item)
         except ParseError as e:
             bad.append(item)
+            messages[item] = str(e)
 
     return {
         'good': good,
-        'bad': bad
+        'bad': bad,
+        'messages': messages
     }
"""

EXPECTED = """\
def check(items):
    \"\"\"
    Returns:
        Good and bad items and messages
    \"\"\"
    good = []
    bad = []
    messages = {}

    for item in items:
        try:
            parse(item)
            good.append(item)
        except ParseError as e:
            bad.append(item)
            messages[item] = str(e)

    return {
        'good': good,
        'bad': bad,
        'messages': messages
    }
"""


def _hunk():
    (h,) = list(parse_unified_diff_exact_plus(DIFF, "check.py"))
    return h


def _lines(text):
    return text.splitlines(keepends=True)


def test_the_hunk_has_the_shape_under_test():
    h = _hunk()
    assert _added_lines_straddle_context(h)
    assert len(h["removed_lines"]) != len(h["added_lines"])      # not the 1:1 surgical path
    # One context anchor is not in the file, so the structure cannot be mapped.
    assert _apply_changes_by_structure(_lines(ORIGINAL), h, 1) is None


def test_content_based_does_not_bunch_straddling_additions_at_one_point():
    original = _lines(ORIGINAL)
    out = apply_surgical_changes_by_content(list(original), _hunk(), 1)
    # Unchanged: the caller applies the hunk by position instead.
    assert out == original


def test_each_addition_lands_where_the_hunk_has_it():
    out = "".join(apply_diff_with_difflib_hybrid_forced("check.py", DIFF, _lines(ORIGINAL)))
    assert out == EXPECTED
    compile(out, "check.py", "exec")
    lines = out.splitlines()
    # Membership by neighbour, not by index: each added line follows its context line.
    assert lines[lines.index("    bad = []") + 1] == "    messages = {}"
    assert lines[lines.index("            bad.append(item)") + 1] == "            messages[item] = str(e)"
    assert lines[lines.index("        'bad': bad,") + 1] == "        'messages': messages"


def test_a_contiguous_block_is_still_placed_by_content():
    # The flatten step keeps its job: one run of additions replacing lines
    # found by content when the context differs from the file.
    original = _lines("a = 1\nb = 2\nold_one()\nold_two()\nc = 3\n")
    diff = ("diff --git a/f.py b/f.py\n--- a/f.py\n+++ b/f.py\n@@ -1,5 +1,6 @@\n"
            " a = 1\n b = 22\n-old_one()\n-old_two()\n+new_one()\n+new_two()\n+new_three()\n c = 3\n")
    (h,) = list(parse_unified_diff_exact_plus(diff, "f.py"))
    assert not _added_lines_straddle_context(h)
    out = apply_surgical_changes_by_content(list(original), h, 0)
    assert "".join(out) == "a = 1\nb = 2\nnew_one()\nnew_two()\nnew_three()\nc = 3\n"
