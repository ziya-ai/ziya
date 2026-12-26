"""
Overlapping hunks are merged from where their bodies are in the file and
from what each hunk changes, not from header line numbers and whole new sides.

merge_overlapping_hunks took the merged region from the hunks' header line
numbers and rebuilt its old side from the file at those numbers, then spliced
each hunk's complete new side over the region in turn.  Two things went wrong
together (case MRE_overlapping_hunks: five hunks, every header one line low,
hunks 1/4 and 2/5 over the same lines):

* the region was one line above the lines the hunks were written against, so
  the splice replaced a line no hunk mentions (the blank line 8, the
  "# Transform the item" comment) and left the hunks' last line in place
  beside its copy from the new side ("count += 1" three times);
* of two hunks over the same lines the second splice overwrote the first, so
  the additions of hunks 4 and 5 were dropped.

The stage reported all five hunks applied.

Now each hunk is located by its old side, turned into edits on file lines,
and the group's edits are combined: the same edit twice is made once, two
insertions at one place are both kept in the diff's order, and two different
changes to the same lines are not merged at all.
"""
import os

import pytest

from app.utils.code_util import use_git_to_apply_code_diff
from app.utils.diff_utils.application.overlapping_hunks_fix import (fix_overlapping_hunks,
                                                                    merge_overlapping_hunks)
from app.utils.diff_utils.parsing.diff_parser import parse_unified_diff_exact_plus

CASE = os.path.join(os.path.dirname(__file__), "diff_test_cases", "MRE_overlapping_hunks")
L = [f"line {i:02d}" for i in range(1, 21)]
SRC = "\n".join(L) + "\n"
HDR = "diff --git a/f.txt b/f.txt\n--- a/f.txt\n+++ b/f.txt\n"


def _hunk(start, pre, body, post):
    old = len(pre) + len(post) + sum(1 for b in body if b[0] == "-")
    new = len(pre) + len(post) + sum(1 for b in body if b[0] == "+")
    return (f"@@ -{start},{old} +{start},{new} @@\n" + "".join(f" {x}\n" for x in pre)
            + "".join(f"{b}\n" for b in body) + "".join(f" {x}\n" for x in post))


def _apply_merged(src, merged):
    """Apply hunks bottom-up.  A merged hunk's old side must be at its own
    old_start; a hunk that was not merged still has the diff's header, so it
    is applied where its old side is."""
    lines = src.split("\n")
    for h in sorted(merged, key=lambda h: -h["old_start"]):
        at = h["old_start"] - 1
        n = len(h["old_block"])
        if "merged_from" in h:
            assert lines[at:at + n] == h["old_block"], "old side is not at old_start"
            assert n == h["old_count"]
        else:
            at = next(i for i in range(len(lines)) if lines[i:i + n] == h["old_block"])
        lines[at:at + len(h["old_block"])] = h["new_lines"]
    return lines


def _apply(tmp_path, monkeypatch, diff, src=SRC, name="f.txt"):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    p = tmp_path / name
    p.write_text(src)
    result = use_git_to_apply_code_diff(diff, str(p))
    return result, p.read_text().splitlines()


# -- the merge itself ------------------------------------------------------------------

def test_headers_one_line_low_merge_at_the_bodies():
    # Both headers say line 4; the bodies start at line 5.
    diff = HDR + _hunk(4, L[4:7], ["+INS A1", "+INS A2"], L[7:10]) + _hunk(4, L[4:7], ["+INS B"], L[7:10])
    hunks = parse_unified_diff_exact_plus(diff, "f.txt")
    merged = fix_overlapping_hunks(hunks, SRC)
    assert len(merged) == 1 and merged[0]["merged_from"] == [0, 1]      # premise: they merge
    assert merged[0]["old_start"] == 5                                    # where the body is
    assert merged[0]["old_block"] == L[4:10]
    # Both insertions, in the diff's order, and every file line once.
    assert _apply_merged(SRC, merged) == L[:7] + ["INS A1", "INS A2", "INS B"] + L[7:] + [""]


def test_the_same_hunk_twice_is_one_change():
    h = _hunk(5, L[4:7], ["-" + L[7], "+REPL"], L[8:10])
    merged = fix_overlapping_hunks(parse_unified_diff_exact_plus(HDR + h + h, "f.txt"), SRC)
    assert len(merged) == 1
    assert _apply_merged(SRC, merged) == L[:7] + ["REPL"] + L[8:] + [""]


def test_overlap_by_shared_context_keeps_both_changes():
    # Hunk 2's leading context is hunk 1's trailing context.
    diff = HDR + _hunk(5, L[4:7], ["+INS A"], L[7:10]) + _hunk(8, L[7:10], ["-" + L[10], "+REPL 11"], L[11:13])
    merged = fix_overlapping_hunks(parse_unified_diff_exact_plus(diff, "f.txt"), SRC)
    assert len(merged) == 1
    assert _apply_merged(SRC, merged) == L[:7] + ["INS A"] + L[7:10] + ["REPL 11"] + L[11:] + [""]


def test_two_different_changes_to_one_line_are_not_merged():
    diff = (HDR + _hunk(5, L[4:7], ["-" + L[7], "+REPL A"], L[8:10])
            + _hunk(5, L[4:7], ["-" + L[7], "+REPL B"], L[8:10]))
    hunks = parse_unified_diff_exact_plus(diff, "f.txt")
    assert merge_overlapping_hunks(hunks, [0, 1], SRC) is None
    out = fix_overlapping_hunks(hunks, SRC)
    assert len(out) == 2 and not any("merged_from" in h for h in out)    # left as they came


def test_an_insertion_inside_lines_another_hunk_removes_is_not_merged():
    diff = (HDR + _hunk(5, L[4:6], ["-" + L[6], "-" + L[7], "+REPL"], L[8:10])
            + _hunk(5, L[4:7], ["+INS"], L[7:10]))
    assert merge_overlapping_hunks(parse_unified_diff_exact_plus(diff, "f.txt"), [0, 1], SRC) is None


def test_a_hunk_whose_old_side_is_not_in_the_file_is_not_merged():
    diff = (HDR + _hunk(5, L[4:7], ["+INS A"], L[7:10])
            + _hunk(5, [L[4], "not in the file", L[6]], ["+INS B"], L[7:10]))
    assert merge_overlapping_hunks(parse_unified_diff_exact_plus(diff, "f.txt"), [0, 1], SRC) is None


def test_the_case_diff_merges_without_losing_or_repeating_a_line():
    src = open(os.path.join(CASE, "original.py")).read()
    diff = open(os.path.join(CASE, "changes.diff")).read()
    hunks = parse_unified_diff_exact_plus(diff, "test.py")
    added = [l for h in hunks for l in h["added_lines"]]
    assert len(added) == 7                                               # premise: 7 added lines
    merged = fix_overlapping_hunks(hunks, src)
    assert len(merged) == 3                                              # 1+4, 2+5, 3
    out = _apply_merged(src, merged)
    # The diff only adds: without the added lines the file is the original.
    rest = list(out)
    for a in added:
        rest.remove(a)                                                   # each present (once per hunk line)
    assert rest == src.split("\n")


# -- through the applier, as the regression runner calls it ---------------------------

def test_the_case_diff_applies_without_losing_or_repeating_a_line(tmp_path, monkeypatch):
    src = open(os.path.join(CASE, "original.py")).read()
    diff = open(os.path.join(CASE, "changes.diff")).read()
    result, out = _apply(tmp_path, monkeypatch, diff, src, "test.py")
    assert result["status"] == "success" and sorted(result["succeeded"]) == [1, 2, 3, 4, 5]
    added = [l[1:] for l in diff.splitlines() if l.startswith("+") and not l.startswith("+++")]
    rest = list(out)
    for a in added:
        assert a in rest, f"added line dropped: {a!r}"
        rest.remove(a)
    assert rest == src.splitlines()                # was: line 8 and a comment gone, "count += 1" x3
    compile("\n".join(out), "test.py", "exec")


def test_conflicting_hunks_do_not_damage_the_lines_around_them(tmp_path, monkeypatch):
    diff = (HDR + _hunk(4, L[4:7], ["-" + L[7], "+REPL A"], L[8:10])
            + _hunk(4, L[4:7], ["-" + L[7], "+REPL B"], L[8:10]))
    result, out = _apply(tmp_path, monkeypatch, diff)
    # Whichever replacement the applier ends with, every other line is there once.
    kept = [x for x in out if x in L]
    assert kept == L[:7] + L[8:]                   # was: line 04 gone, line 10 twice
    assert [x for x in out if x not in L] in (["REPL A"], ["REPL B"])
    assert result["changes_written"] is True
