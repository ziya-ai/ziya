"""A hunk whose removed line is not in the file is failed, never written.

The hunk below was written against a ``.diff-header`` rule that had
``padding-bottom: 4px !important;``.  The file's rule has other lines
instead.  Six of the hunk's old lines still resemble the file (ratio 0.72,
above the 0.7 threshold), so the difflib stage places it by fuzzy match with
mismatching context.  Surgical and content-based application then find
nothing to remove, and the "standard" fallback used to write the hunk's new
block over the slice: it deleted ``background-color`` (a line the diff never
names), replaced a different ``padding`` line and rewrote a context line,
and the pipeline reported ``success``.

tests/diff_test_cases/MRE_css_padding_real_file is the same hunk against the
real file.  There the write was only prevented by chance: the added line
``padding: 0 !important;`` also occurs in the next CSS rule, 20 lines on,
which the idempotency guard read as "already applied".  This test uses an
added line that occurs nowhere else, so nothing but the rule under test
stops the write.
"""
import os

import pytest

from app.utils.diff_utils.application.patch_apply import _removed_lines_missing_near
from app.utils.diff_utils.pipeline.pipeline_manager import apply_diff_pipeline

TARGET = "frontend/src/components/Styles.tsx"

HEAD = "".join(f"        .rule-{i} {{\n            width: {i}px;\n        }}\n \n" for i in range(12))
TAIL = "".join(f" \n        .tail-{i} {{\n            left: {i}px;\n        }}\n" for i in range(12))

STALE_RULE = (
    "        .diff-header {\n"
    "            height: auto;\n"
    "            overflow: visisble !important;\n"
    "            background-color: ${isDarkMode ? '#1f1f1f' : '#f6f8fa'};\n"
    "            padding: 0px 16px 12px;\n"
    "            box-sizing: border-box !important;\n"
    "        }\n"
)
MATCHING_RULE = (
    "        .diff-header {\n"
    "            height: auto;\n"
    "            overflow: visible !important;\n"
    "            padding-bottom: 4px !important;\n"
    "            box-sizing: border-box !important;\n"
    "        }\n"
)

DIFF = f"""diff --git a/{TARGET} b/{TARGET}
--- a/{TARGET}
+++ b/{TARGET}
@@ -49,6 +49,6 @@
         .diff-header {{
             height: auto;
             overflow: visible !important;
-            padding-bottom: 4px !important;
+            padding: 1px !important;
             box-sizing: border-box !important;
         }}
"""


def _apply(tmp_path, monkeypatch, rule):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    path = tmp_path / TARGET
    path.parent.mkdir(parents=True)
    original = HEAD + rule + TAIL
    path.write_text(original, encoding="utf-8")
    result = apply_diff_pipeline(DIFF, str(path))
    return original, path.read_text(encoding="utf-8"), result


def test_hunk_whose_removed_line_is_absent_is_failed_and_nothing_is_written(tmp_path, monkeypatch):
    original, after, result = _apply(tmp_path, monkeypatch, STALE_RULE)
    assert after == original, "a line the diff never names was changed"
    assert "background-color: ${isDarkMode" in after
    assert result.get("status") not in ("success", "already_applied", "partial"), result
    assert not result.get("changes_written"), result
    assert result.get("failed") == [1] and not result.get("already_applied"), result


def test_the_same_hunk_applies_where_its_removed_line_exists(tmp_path, monkeypatch):
    """Positive control: the path runs, and the diff is a valid one."""
    original, after, result = _apply(tmp_path, monkeypatch, MATCHING_RULE)
    assert result.get("status") == "success" and result.get("changes_written"), result
    assert after == original.replace("padding-bottom: 4px !important;", "padding: 1px !important;")


@pytest.mark.parametrize("removed, missing", [
    (["            padding-bottom: 4px !important;"], ["            padding-bottom: 4px !important;"]),
    (["    padding: 0px 16px 12px;  "], []),            # present; whitespace differs
    (["", "   "], []),                                  # blank lines are not evidence
    ([], []),
])
def test_removed_lines_missing_near(removed, missing):
    lines = (HEAD + STALE_RULE + TAIL).splitlines(True)
    assert _removed_lines_missing_near(lines, removed, 48) == missing


def test_removed_line_outside_the_window_counts_as_missing():
    lines = ["x = 1\n"] + ["pass\n"] * 200
    assert _removed_lines_missing_near(lines, ["x = 1"], 150) == ["x = 1"]
    assert _removed_lines_missing_near(lines, ["x = 1"], 10) == []
