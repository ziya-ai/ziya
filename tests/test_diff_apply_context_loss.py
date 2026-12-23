"""Applying a diff deleted code that no hunk mentioned (2026-12-21).

A five-hunk diff was applied to frontend/src/components/MUIChatHistory.tsx.
Every hunk was reported as succeeded, and the 17 lines above the last hunk
(a block the diff did not touch) were gone; the build failed on the names it
defined.  Three defects, one after the other:

  A. ``parse_patch_output`` read patch's summary line, "1 out of 5 hunks
     failed--saving rejects to -", as a second status of the hunk named last.
     Hunk 5, which patch had applied, was recorded as failed.
  B. The difflib stage found hunk 5 in the file and put pipeline id 5 on the
     skip list.  The appliers read the diff of the hunks left over (1 and 5),
     where hunk 5 is number 2, so the skip matched nothing and the hunk was
     applied a second time.
  C. ``_apply_changes_by_structure`` located the hunk's leading blank context
     line at a blank line 18 lines up and rebuilt the span between its
     anchors from the hunk's lines alone, dropping everything else in it.

Each defect is pinned on its own, and the incident is replayed in miniature
through ``apply_diff_pipeline``.
"""
import os

import pytest

from app.utils.diff_utils.application import patch_apply
from app.utils.diff_utils.application.git_diff import parse_patch_output
from app.utils.diff_utils.application.patch_apply import (
    _apply_changes_by_structure,
    apply_diff_with_difflib_hybrid_forced,
    apply_surgical_changes_by_content,
)
from app.utils.diff_utils.parsing.diff_parser import parse_unified_diff_exact_plus
from app.utils.diff_utils.pipeline import pipeline_manager as pm
from app.utils.diff_utils.pipeline.diff_pipeline import DiffPipeline, HunkStatus, PipelineStage

REL = "src/History.tsx"
HEADER = [f"diff --git a/{REL} b/{REL}", f"--- a/{REL}", f"+++ b/{REL}"]

OLD_IMPORT = "import React, { useMemo } from 'react';"
NEW_IMPORT = "import React, { useMemo, useSyncExternalStore } from 'react';"
FILLER = [f"const filler{n} = {n};" for n in range(4, 31)]

# The block no hunk mentions.  It sits between two blank lines, directly
# above the last hunk, as the treeData debounce block did.
UNMENTIONED = [
    "  // Debounce updates: rebuild once things settle.",
    "  const [tree, setTree] = useState([]);",
    "  const treeRef = useRef(tree);",
    "  treeRef.current = tree;",
    "  useEffect(() => {",
    "    setTree(visibleRef.current);",
    "  }, [visible]);",
]

OLD_RETURN = ["    return { current, active };", "  }, [current, streaming, running]);"]
NEW_RETURN = ["    return { current, active, paused };", "  }, [current, streaming, running, paused]);"]
PAUSED = "  const paused = useSyncExternalStore(subscribe, getPaused);"


def _file(import_line, with_extra_filler, with_paused, returns):
    lines = ["import { drag } from './drag';", import_line, "import { a } from './a';"]
    for row in FILLER:
        lines.append(row)
        if with_extra_filler and row == "const filler15 = 15;":
            lines.append("const added = 'by hunk 2';")
    lines += ["function History() {", "  const total = count(rows);", ""]
    lines += UNMENTIONED
    lines += ["", "  // Virtualization: flatten visible nodes",
              "  const expanded = useMemo(() => new Set(nodes), [nodes]);"]
    if with_paused:
        lines.append(PAUSED)
    lines += ["  const foldCtx = useMemo(() => {", "    const active = new Set();",
              "    streaming.forEach(id => active.add(id));",
              "    running.forEach(id => active.add(id));"]
    lines += returns
    lines += ["  const flat = useMemo(", "    () => flatten(treeRef.current, expanded),",
              "    [tree, expanded]);", "  return flat;", "}"]
    return "\n".join(lines) + "\n"


BEFORE = _file(OLD_IMPORT, False, False, OLD_RETURN)
EXPECTED = _file(NEW_IMPORT, True, True, NEW_RETURN)
# What system patch leaves: it applies hunks 2 and 3 and rejects hunk 1.
AFTER_SYSTEM_PATCH = _file(OLD_IMPORT, True, True, NEW_RETURN)

HUNK_1 = [
    # As the model wrote it: a blank context line where the file has an import.
    "@@ -1,5 +1,5 @@",
    " ",
    f"-{OLD_IMPORT}",
    f"+{NEW_IMPORT}",
]
HUNK_2 = [
    "@@ -14,3 +14,4 @@",
    " const filler14 = 14;",
    " const filler15 = 15;",
    "+const added = 'by hunk 2';",
    " const filler16 = 16;",
]
HUNK_3 = [
    "@@ -41,11 +42,12 @@",
    " ",
    "   // Virtualization: flatten visible nodes",
    "   const expanded = useMemo(() => new Set(nodes), [nodes]);",
    f"+{PAUSED}",
    "   const foldCtx = useMemo(() => {",
    "     const active = new Set();",
    "     streaming.forEach(id => active.add(id));",
    "     running.forEach(id => active.add(id));",
    *[f"-{line}" for line in OLD_RETURN],
    *[f"+{line}" for line in NEW_RETURN],
    "   const flat = useMemo(",
    "     () => flatten(treeRef.current, expanded),",
]
DIFF = "\n".join(HEADER + HUNK_1 + HUNK_2 + HUNK_3) + "\n"


def _parse(diff_text):
    return list(parse_unified_diff_exact_plus(diff_text, REL))


def _lines(text):
    return text.splitlines(True)


def _write(tmp_path, text):
    path = tmp_path / REL
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_fixture_is_what_it_claims():
    # The block is in every state of the file, and the states differ only in
    # the lines the hunks name.
    block = "\n".join(UNMENTIONED) + "\n"
    for text in (BEFORE, AFTER_SYSTEM_PATCH, EXPECTED):
        assert text.count(block) == 1
    assert len(_parse(DIFF)) == 3
    assert len(EXPECTED.splitlines()) == len(BEFORE.splitlines()) + 2


# ── A: patch's summary line is not a hunk status ──────────────────────────

BSD_OUTPUT = """Hmm...  Looks like a unified diff to me...
The text leading up to this was:
--------------------------
|diff --git a/src/History.tsx b/src/History.tsx
|--- a/src/History.tsx
|+++ b/src/History.tsx
--------------------------
Patching file 'src/History.tsx' using Plan A...
Hunk #1 failed at 1.
Hunk #2 succeeded at 41.
Hunk #3 succeeded at 769.
Hunk #4 succeeded at 1021.
Hunk #5 succeeded at 4145.
1 out of 5 hunks failed--saving rejects to -
@@ -1,2 +1,2 @@
 
-import React, { useMemo } from 'react';
+import React, { useMemo, useSyncExternalStore } from 'react';
done
"""


class TestPatchSummaryLine:
    def test_last_hunk_keeps_its_own_status(self):
        status = parse_patch_output(BSD_OUTPUT)
        assert status[1]["status"] == "failed"          # the parser read the hunk lines
        assert {n: status[n]["status"] for n in (2, 3, 4)} == {2: "succeeded", 3: "succeeded", 4: "succeeded"}
        assert status[5]["status"] == "succeeded", (
            "the summary line '1 out of 5 hunks failed' was read as a status of "
            "hunk 5, which patch had applied; later stages then apply it again"
        )
        assert status[5]["position"] == 4145

    def test_gnu_summary_line(self):
        out = ("Patching file src/History.tsx using Plan A...\n"
               "Hunk #1 succeeded at 3.\n"
               "Hunk #2 succeeded at 9 with fuzz 1.\n"
               "1 out of 2 hunks FAILED -- saving rejects to file src/History.tsx.rej\n")
        status = parse_patch_output(out)
        assert status[2]["status"] == "succeeded"
        assert status[2]["fuzz"] == 1

    def test_rejected_hunk_body_is_not_read_as_status(self):
        # With --reject-file=- the rejected hunks follow the summary on
        # stdout.  They are file content, whatever words they contain.
        out = ("Patching file 'a.py' using Plan A...\n"
               "Hunk #1 failed at 1.\n"
               "Hunk #2 succeeded at 20.\n"
               "1 out of 2 hunks failed--saving rejects to -\n"
               "@@ -1,2 +1,2 @@\n"
               "-    log('Hunk #2 failed at 20.')\n"
               "+    log('already applied')\n"
               "done\n")
        status = parse_patch_output(out)
        assert status[1]["status"] == "failed"
        assert status[2] == {"status": "succeeded", "position": 20, "fuzz": 0,
                             "reversed_or_applied_detected": False}

    def test_a_second_file_is_read_after_the_first_files_summary(self):
        out = ("Patching file 'a.py' using Plan A...\n"
               "Hunk #1 failed at 1.\n"
               "1 out of 1 hunks failed--saving rejects to -\n"
               "@@ -1 +1 @@\n-x\n+y\n"
               "Patching file 'b.py' using Plan A...\n"
               "Hunk #2 succeeded at 7.\n"
               "done\n")
        status = parse_patch_output(out)
        assert status[1]["status"] == "failed"
        assert status[2]["status"] == "succeeded"


# ── B: the skip list names hunks as the applier numbers them ──────────────

class TestSkipListNumbering:
    def _run(self, tmp_path, monkeypatch):
        path = _write(tmp_path, AFTER_SYSTEM_PATCH)
        pipeline = DiffPipeline(path, DIFF)
        pipeline.initialize_hunks(_parse(DIFF))
        # As after the system patch stage of the incident: hunk 2 applied and
        # recorded; hunk 3 applied and not recorded; hunk 1 rejected.
        pipeline.update_hunk_status(2, PipelineStage.SYSTEM_PATCH, HunkStatus.SUCCEEDED)
        pipeline.update_stage(PipelineStage.DIFFLIB)
        remaining = pipeline.extract_remaining_hunks()
        assert [h["old_start"] for h in _parse(remaining)] == [1, 41]

        calls = []
        for name in ("apply_diff_with_difflib_hybrid_forced", "apply_diff_with_difflib_hybrid_forced_hunks"):
            real = getattr(pm, name)

            def spy(file_path, diff_or_hunks, original_lines, skip_hunks=None, _real=real):
                hunks = _parse(diff_or_hunks) if isinstance(diff_or_hunks, str) else diff_or_hunks
                calls.append(({h["old_start"]: h["number"] for h in hunks}, list(skip_hunks or [])))
                return _real(file_path, diff_or_hunks, original_lines, skip_hunks=skip_hunks)

            monkeypatch.setattr(pm, name, spy)
        pm.run_difflib_stage(pipeline, path, remaining, _lines(AFTER_SYSTEM_PATCH), True)
        return pipeline, path, calls

    def test_skip_list_holds_the_appliers_numbers(self, tmp_path, monkeypatch):
        pipeline, _path, calls = self._run(tmp_path, monkeypatch)
        assert calls, "the difflib applier was never reached"
        numbers, skipped = calls[0]
        # Pipeline hunk 3 is in the file; the stage found it there.
        assert pipeline.result.hunks[3].status == HunkStatus.SUCCEEDED
        assert set(skipped) <= set(numbers.values()), (
            f"skip list {skipped} names hunks the applier does not have "
            f"(it has {sorted(numbers.values())}): pipeline ids were passed"
        )
        assert numbers[41] in skipped, (
            "the hunk already in the file is not skipped, so it is applied a second time"
        )
        assert numbers[1] not in skipped

    def test_the_file_gets_the_one_missing_hunk_and_nothing_else(self, tmp_path, monkeypatch):
        pipeline, path, _calls = self._run(tmp_path, monkeypatch)
        assert open(path, encoding="utf-8").read() == EXPECTED
        assert {i: t.status for i, t in pipeline.result.hunks.items()} == {
            1: HunkStatus.SUCCEEDED, 2: HunkStatus.SUCCEEDED, 3: HunkStatus.SUCCEEDED}


class TestSkipComesFirst:
    DIFF = "\n".join(HEADER + ["@@ -1,3 +1,3 @@", " a", "-b", "+x", " c"]) + "\n"
    FILE = ["a\n", "b\n", "c\n"]

    def test_the_hunk_applies_when_not_skipped(self):
        out = apply_diff_with_difflib_hybrid_forced(REL, self.DIFF, list(self.FILE))
        assert out == ["a\n", "x\n", "c\n"]

    def test_a_skipped_hunk_is_not_applied_by_the_short_content_path(self):
        # Its old lines still match and its added line is short, which is what
        # the exact-match shortcut looks for.  The shortcut ran before the
        # skip list was consulted.
        out = apply_diff_with_difflib_hybrid_forced(REL, self.DIFF, list(self.FILE), skip_hunks=[1])
        assert out == self.FILE


# ── C: the structure rebuild deletes only what the hunk removes ───────────

class TestStructureRebuildKeepsUnmentionedLines:
    def _hunk(self):
        return _parse("\n".join(HEADER + HUNK_3) + "\n")[0]

    def _pos(self, text):
        return text.splitlines().index("  // Virtualization: flatten visible nodes")

    def test_shape_is_the_one_that_reaches_the_rebuild(self):
        assert patch_apply._added_lines_straddle_context(self._hunk())

    def test_hunk_not_yet_applied_is_applied_and_the_block_above_survives(self):
        before = _lines(_file(NEW_IMPORT, True, False, OLD_RETURN))
        want = _lines(EXPECTED)
        for position in (self._pos(BEFORE) + 1, self._pos(BEFORE)):
            out = _apply_changes_by_structure(list(before), self._hunk(), position)
            assert out is not None, "the rebuild declined a hunk whose lines are all accounted for"
            missing = [l for l in UNMENTIONED if l + "\n" not in out]
            assert not missing, f"lines no hunk mentions were deleted: {missing}"
            assert out == want

    def test_hunk_already_in_the_file_changes_nothing(self):
        applied = _lines(EXPECTED)
        position = self._pos(EXPECTED)
        out = _apply_changes_by_structure(list(applied), self._hunk(), position)
        assert out is None or out == applied
        # Through the wrapper the applier calls.
        assert apply_surgical_changes_by_content(list(applied), self._hunk(), position) == applied

    def test_lines_the_hunk_does_not_account_for_decline(self):
        # A line the diff never saw sits where the hunk replaces lines.  The
        # old rebuild dropped it without a word.
        text = _file(NEW_IMPORT, True, False, ["    stray();"] + OLD_RETURN)
        out = _apply_changes_by_structure(_lines(text), self._hunk(), self._pos(text))
        assert out is None

    def test_removals_between_anchors_are_still_replaced(self):
        diff = "\n".join(HEADER + ["@@ -1,4 +1,5 @@", " k1", "+ins", " k2", "-mid", "+midnew", " k3"]) + "\n"
        out = _apply_changes_by_structure(["k1\n", "k2\n", "mid\n", "k3\n"], _parse(diff)[0], 0)
        assert out == ["k1\n", "ins\n", "k2\n", "midnew\n", "k3\n"]

    def test_lines_the_diff_left_out_of_its_old_side_and_added_back_are_replaced(self):
        # The diff lists one of three file lines as removed and writes the
        # other two again as additions (the shape of the regression case
        # mui_chat_history_tree_optimization).  Nothing is lost by taking the
        # additions for the whole span, and declining here sent the hunk to a
        # fallback that misplaced it.  Unchanged behaviour, pinned.
        diff = "\n".join(HEADER + ["@@ -1,6 +1,7 @@", " k1", "+ins", " k2",
                                   "-old", "+new", "+", "+keep();", " k3"]) + "\n"
        out = _apply_changes_by_structure(
            ["k1\n", "k2\n", "old\n", "\n", "keep();\n", "k3\n"], _parse(diff)[0], 0)
        assert out == ["k1\n", "ins\n", "k2\n", "new\n", "\n", "keep();\n", "k3\n"]


# ── The incident, through the pipeline ────────────────────────────────────

class TestIncidentEndToEnd:
    def _apply(self, tmp_path, monkeypatch, text):
        path = _write(tmp_path, text)
        monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
        monkeypatch.chdir(tmp_path)
        result = pm.apply_diff_pipeline(DIFF, path, user_codebase_dir=str(tmp_path))
        return result, open(path, encoding="utf-8").read()

    def test_every_hunk_lands_and_the_block_above_the_last_one_survives(self, tmp_path, monkeypatch):
        result, after = self._apply(tmp_path, monkeypatch, BEFORE)
        missing = [l for l in UNMENTIONED if l not in after.splitlines()]
        assert not missing, f"lines no hunk mentions were deleted: {missing}"
        assert after == EXPECTED
        assert result["status"] == "success"
        assert sorted(result["succeeded"]) == [1, 2, 3]

    def test_applying_it_twice_changes_nothing(self, tmp_path, monkeypatch):
        _result, after = self._apply(tmp_path, monkeypatch, EXPECTED)
        assert after == EXPECTED

    def test_applying_it_to_the_half_applied_file(self, tmp_path, monkeypatch):
        # The state a rejected first hunk leaves for a second attempt.
        _result, after = self._apply(tmp_path, monkeypatch, AFTER_SYSTEM_PATCH)
        assert after == EXPECTED
