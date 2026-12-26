"""A hunk placed by the fuzzy stage is applied from its own structure.

Four defects of the difflib stage, each of which wrote a wrong file and
reported the hunk applied (found 2026-12-26):

1. ``apply_surgical_changes_by_content`` looked up each removed line by
   content, first hit from 20 lines above the hunk, and put every added line
   at the first of them.  A removed ``\"\"\"`` matched the docstring of the
   function above.
2. A pure insertion whose neighbouring context line is stale was located at
   the right position and then written below the hunk's whole old side.
3. Two hunks that change the same line differently: a second hunk that
   *deletes* a line the first one replaced deleted the replacement, by index.
4. On a diff written against a copy of the file indented one level less:
   the context line above an insertion was searched for again and the first
   hit taken (an outer ``try:``); a trailing run of added lines equal to
   lines already in the file was dropped; added lines kept the diff's
   indentation.

``application/hunk_alignment.py`` maps the hunk's old side onto file lines
and applies the hunk's markers there, or declines.  Every test goes through
``apply_diff_pipeline`` and checks which stage decided the hunk, so it
cannot pass because an earlier stage happened to apply the diff.
"""
import pytest

from app.utils.diff_utils.application.hunk_alignment import (apply_hunk_by_alignment, indent_shift,
                                                             shift_line)
from app.utils.diff_utils.parsing.diff_parser import parse_unified_diff_exact_plus
from app.utils.diff_utils.pipeline.pipeline_manager import apply_diff_pipeline
from app.utils.diff_utils.validation.validators import normalize_line_for_comparison as norm


def _hdr(name):
    return f"diff --git a/{name} b/{name}\n--- a/{name}\n+++ b/{name}\n"


def _apply(tmp_path, monkeypatch, name, src, body):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    path = tmp_path / name
    path.write_text(src, encoding="utf-8")
    result = apply_diff_pipeline(_hdr(name) + body, str(path))
    return result, path.read_text(encoding="utf-8")


def _stages(result):
    return {int(k): v.get("stage") for k, v in (result.get("hunk_statuses") or {}).items()}


def _with(src, edits):
    """``src`` with ``{line number: replacement lines}`` applied (1-based;
    key ``(n, 'after')`` inserts after line n)."""
    out = []
    for n, line in enumerate(src.splitlines(), start=1):
        if n in edits:
            out.extend(edits[n])
        else:
            out.append(line)
        out.extend(edits.get((n, "after"), []))
    return "\n".join(out) + "\n"


# -- 1. removed lines are taken where the hunk has them ---------------------------------

SRC_DOC = '''class Config:
    def get_url(self):
        """
        Return the url.
        """
        return self._url

    """
    internal notes
    """
    x = 1
    y = 2
    z = 3
'''
# The context line ``return self.url`` is stale (the file has ``_url``), so
# no exact stage takes the hunk.  The removed opener is the THIRD triple
# quote below the search start; the first one closes nothing the hunk names.
DIFF_DOC = '''@@ -3,9 +3,8 @@
         """
         Return the url.
         """
         return self.url
 
-    """
-    internal notes
-    """
+    # internal notes
+    # more notes
     x = 1
     y = 2
'''


def test_a_removed_line_that_also_occurs_above_the_hunk_is_removed_where_the_hunk_has_it(
        tmp_path, monkeypatch):
    result, out = _apply(tmp_path, monkeypatch, "notes.txt", SRC_DOC, DIFF_DOC)
    assert _stages(result) == {1: "difflib"}
    assert result["status"] == "success"
    # was: line 3 (the docstring opener) deleted and both comments put there
    assert out == _with(SRC_DOC, {8: ["    # internal notes", "    # more notes"], 9: [], 10: []})


def test_added_lines_go_to_their_own_removed_line_not_to_the_first_one():
    """Two removed lines apart from each other, one added line at the second.
    The content search deleted both and put the added line at the first."""
    from app.utils.diff_utils.application.patch_apply import apply_surgical_changes_by_content
    src = ["a\n", "EXTRA\n", "b\n", "c\n", "d\n", "e\n", "EXTRA\n", "f\n"]
    diff = _hdr("f.txt") + "@@ -1,6 +1,5 @@\n a\n-b\n c\n d\n-e\n+E\n f\n"
    hunk = parse_unified_diff_exact_plus(diff, "f.txt")[0]
    out = apply_surgical_changes_by_content(list(src), hunk, 0)
    assert out == ["a\n", "EXTRA\n", "c\n", "d\n", "E\n", "EXTRA\n", "f\n"]


# -- 2. a stale context line beside an insertion ------------------------------------------

SRC_VALUES = "".join(f"const value{i} = compute{i}(input{i});\n" for i in range(1, 61))
DIFF_VALUES = '''@@ -3,6 +3,7 @@
 const value3 = compute3(input3);
 const value4 = compute4(input4);
 const value5 = compute5(input5, staleArgument);
+const first = 'inserted by hunk one';
 const value6 = compute6(input6);
 const value7 = compute7(input7);
 const value8 = compute8(input8);
@@ -49,6 +50,7 @@
 const value49 = compute49(input49);
 const value50 = compute50(input50);
 const value51 = compute51(input51, staleArgument);
+const third = 'inserted by hunk two';
 const value52 = compute52(input52);
 const value53 = compute53(input53);
 const value54 = compute54(input54);
'''


def test_an_insertion_beside_a_stale_context_line_lands_between_its_own_neighbours(
        tmp_path, monkeypatch):
    result, out = _apply(tmp_path, monkeypatch, "sample.ts", SRC_VALUES, DIFF_VALUES)
    assert _stages(result) == {1: "difflib", 2: "difflib"}
    assert result["status"] == "success"
    # was: after value8 and after value54, below each hunk's whole old side
    assert out == _with(SRC_VALUES, {(5, "after"): ["const first = 'inserted by hunk one';"],
                                     (51, "after"): ["const third = 'inserted by hunk two';"]})
    assert "staleArgument" not in out            # the file's own line is kept


# -- 3. two hunks over the same line ------------------------------------------------------

L = [f"line {i:02d}" for i in range(1, 21)]
SRC_LINES = "\n".join(L) + "\n"


def _hunk(start, pre, body, post):
    old = len(pre) + len(post) + sum(1 for b in body if b[0] == "-")
    new = len(pre) + len(post) + sum(1 for b in body if b[0] == "+")
    return (f"@@ -{start},{old} +{start},{new} @@\n" + "".join(f" {x}\n" for x in pre)
            + "".join(f"{b}\n" for b in body) + "".join(f" {x}\n" for x in post))


REPLACE_A = _hunk(4, L[3:6], ["-" + L[6], "+REPL A"], L[7:10])


@pytest.mark.parametrize("second", [
    _hunk(4, L[3:6], ["-" + L[6], "+REPL B"], L[7:10]),              # replaces it differently
    _hunk(4, L[3:6], ["-" + L[6]], L[7:10]),                         # deletes it (was: deleted REPL A)
    _hunk(4, L[3:6], ["-" + L[6], "-" + L[7], "+REPL B"], L[8:11]),  # replaces it and the next line
], ids=["replace", "delete", "wider-replace"])
def test_the_second_of_two_hunks_changing_one_line_is_reported_failed(tmp_path, monkeypatch, second):
    result, out = _apply(tmp_path, monkeypatch, "f.txt", SRC_LINES, REPLACE_A + second)
    assert out == _with(SRC_LINES, {7: ["REPL A"]})                  # the first hunk, nothing else
    assert result["status"] == "partial"
    assert result["succeeded"] == [1] and result["failed"] == [2]


def test_a_deletion_at_a_fuzzy_position_takes_the_named_line_not_the_slot(tmp_path, monkeypatch):
    """The positive side of the deletion check: with a stale context line the
    hunk is still applied, and what goes is the line it names."""
    body = _hunk(4, [L[3], L[4], "line 06 as it once was"], ["-" + L[6]], L[7:10])
    result, out = _apply(tmp_path, monkeypatch, "f.txt", SRC_LINES, body)
    assert _stages(result) == {1: "difflib"}
    assert result["status"] == "success"
    assert out == _with(SRC_LINES, {7: []})


# -- 4. a diff written against a copy indented one level less ----------------------------

SRC_TRY = '''def stream(chunks):
    try:
        for chunk in chunks:
            kind = type(chunk)
            log(kind)
            total = total + 1
            try:
                content = chunk.content
                emit(content)
            except Exception as exc:
                report(exc)
    except Exception as outer:
        report(outer)
'''
# Context ``total = total + 2`` is stale.  ``try:`` is the context line above
# the insertion, and an outer ``try:`` stands 5 lines above the inner one.
DIFF_TRY = '''@@ -3,6 +3,8 @@
         for chunk in chunks:
             kind = type(chunk)
             log(kind)
             total = total + 2
             try:
+                if chunk is None:
+                    continue
                 content = chunk.content
                 emit(content)
'''


def test_an_insertion_goes_below_its_own_context_line_not_the_first_line_like_it(
        tmp_path, monkeypatch):
    result, out = _apply(tmp_path, monkeypatch, "stream.py", SRC_TRY, DIFF_TRY)
    assert _stages(result) == {1: "difflib"}
    assert result["status"] == "success"
    assert out == _with(SRC_TRY, {(7, "after"): ["                if chunk is None:",
                                                  "                    continue"]})


SRC_DUP = '''def stream(chunks):
    for chunk in chunks:
        kind = type(chunk)
        label = name(kind)
        content = chunk.content
        if chunk is None:
            continue

        emit(content)
        finish(content)
'''
# The added block ends in ``continue`` and a blank line, which the file also
# has two lines further down.
DIFF_DUP = '''@@ -3,6 +3,10 @@
         kind = type(chunk)
         label = name(kind)
         content = chunk.content.strip()
+        if content is BAD:
+            warn(content)
+            continue
+
         if chunk is None:
             continue
 
'''


def test_added_lines_equal_to_lines_further_down_are_all_written(tmp_path, monkeypatch):
    result, out = _apply(tmp_path, monkeypatch, "dup.py", SRC_DUP, DIFF_DUP)
    assert _stages(result) == {1: "difflib"}
    assert result["status"] == "success"
    assert out == _with(SRC_DUP, {(5, "after"): ["        if content is BAD:",
                                                  "            warn(content)",
                                                  "            continue", ""]})


@pytest.mark.parametrize("name, src, body, edits", [
    ("stream.txt", SRC_TRY, DIFF_TRY, {(7, "after"): ["                if chunk is None:",
                                                      "                    continue"]}),
    ("dup.txt", SRC_DUP, DIFF_DUP, {(5, "after"): ["        if content is BAD:",
                                                   "            warn(content)",
                                                   "            continue", ""]}),
], ids=["context-before", "trailing-run"])
def test_the_single_line_searches_place_the_same_hunks_when_alignment_declines(
        tmp_path, monkeypatch, name, src, body, edits):
    """The searches that remain for hunks alignment cannot map: the context
    line above the insertion is the hit nearest its slot in the matched
    block, and file lines the hunk's own context accounts for are not taken
    for a restatement of its added lines."""
    from app.utils.diff_utils.application import patch_apply
    monkeypatch.setattr(patch_apply, "apply_hunk_by_alignment", lambda *a, **k: None)
    result, out = _apply(tmp_path, monkeypatch, name, src, body)
    assert _stages(result) == {1: "difflib"}
    assert result["status"] == "success"
    assert out == _with(src, edits)


SRC_DEEP = '''class S:
    def stream(self, chunks):
        for chunk in chunks:
            if isinstance(chunk, str):
                kind = "text"
                self.count += 1
                yield chunk
                self.done(chunk)
            else:
                self.skip(chunk)
'''
# Every line of the hunk is 4 spaces shallower than the file; ``+= 2`` is stale.
DIFF_DEEP_REPLACE = '''@@ -4,5 +4,7 @@
         if isinstance(chunk, str):
             kind = "text"
             self.count += 2
-            yield chunk
+            if chunk.startswith("data:"):
+                chunk = chunk[5:]
+            yield chunk.strip()
             self.done(chunk)
'''
# No stale line here; a blank context line the file does not have keeps the
# exact stages from taking the hunk (system patch with --ignore-whitespace
# would apply it at the diff's indentation).
DIFF_DEEP_INSERT = '''@@ -4,5 +4,7 @@
         if isinstance(chunk, str):
             kind = "text"
 
             self.count += 1
+            if not chunk:
+                continue
             yield chunk
'''
DIFF_DEEP_REPLACE_EXACT = '''@@ -4,6 +4,8 @@
         if isinstance(chunk, str):
             kind = "text"
 
             self.count += 1
-            yield chunk
+            if chunk.startswith("data:"):
+                chunk = chunk[5:]
+            yield chunk.strip()
             self.done(chunk)
'''


def test_added_lines_follow_a_uniform_indentation_shift(tmp_path, monkeypatch):
    result, out = _apply(tmp_path, monkeypatch, "deep.txt", SRC_DEEP, DIFF_DEEP_REPLACE)
    assert _stages(result) == {1: "difflib"}
    assert result["status"] == "success"
    assert out == _with(SRC_DEEP, {7: ['                if chunk.startswith("data:"):',
                                       "                    chunk = chunk[5:]",
                                       "                yield chunk.strip()"]})


@pytest.mark.parametrize("body, edits", [
    (DIFF_DEEP_INSERT, {(6, "after"): ["                if not chunk:", "                    continue"]}),
    (DIFF_DEEP_REPLACE_EXACT, {7: ['                if chunk.startswith("data:"):',
                                   "                    chunk = chunk[5:]",
                                   "                yield chunk.strip()"]}),
], ids=["insert", "replace"])
def test_the_shift_also_applies_when_every_context_line_matches(tmp_path, monkeypatch, body, edits):
    """The paths that apply a hunk whose context equals the file's but for
    its indentation (here after dropping a blank context line the file does
    not have) used to write the added lines at the diff's indentation."""
    result, out = _apply(tmp_path, monkeypatch, "deep.txt", SRC_DEEP, body)
    assert _stages(result) == {1: "difflib"}
    assert result["status"] == "success"
    assert out == _with(SRC_DEEP, edits)


# -- the mapping itself --------------------------------------------------------------------

def _one(body, name="f.txt"):
    return parse_unified_diff_exact_plus(_hdr(name) + body, name)[0]


def test_alignment_declines_when_a_removed_line_is_not_in_the_file():
    hunk = _one(_hunk(4, L[3:6], ["-line 07 as it once was", "+NEW"], L[7:10]))
    assert apply_hunk_by_alignment([x + "\n" for x in L], hunk, 3, norm) is None


def test_alignment_declines_when_the_insertion_point_is_among_lines_the_hunk_does_not_mention():
    file_lines = [x + "\n" for x in L[:6] + ["UNMENTIONED"] + L[6:]]
    hunk = _one(_hunk(4, L[3:6], ["+NEW"], L[6:9]))
    assert apply_hunk_by_alignment(file_lines, hunk, 3, norm) is None


def test_alignment_keeps_file_lines_the_hunk_does_not_mention():
    file_lines = [x + "\n" for x in L[:5] + ["UNMENTIONED"] + L[5:]]
    hunk = _one(_hunk(4, L[3:6], ["-" + L[6], "+NEW"], L[7:10]))
    out = apply_hunk_by_alignment(file_lines, hunk, 3, norm)
    assert out == [x + "\n" for x in L[:5] + ["UNMENTIONED", L[5], "NEW"] + L[7:]]


def test_alignment_declines_when_little_of_the_hunk_is_in_the_file():
    hunk = _one(_hunk(4, ["p", "q", "r"], ["+NEW"], ["s", "t", L[9]]))
    assert apply_hunk_by_alignment([x + "\n" for x in L], hunk, 3, norm) is None


def test_indent_shift_needs_one_amount_on_every_matched_line():
    assert indent_shift([("a", "    a"), ("  b", "      b")]) == ("add", "    ")
    assert indent_shift([("    a", "a"), ("      b", "  b")]) == ("cut", "    ")
    assert indent_shift([("a", "    a"), ("b", "  b")]) is None        # two amounts
    assert indent_shift([("a", "    a")]) is None                      # one line proves nothing
    assert indent_shift([("a", "a"), ("b", "b")]) is None              # no shift
    assert shift_line("x = 1", ("add", "    ")) == "    x = 1"
    assert shift_line("", ("add", "    ")) == ""                       # blank lines stay blank
