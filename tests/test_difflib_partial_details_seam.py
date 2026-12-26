"""A hunk the difflib stage cannot place must not discard the hunks it placed.

``apply_diff_with_difflib_hybrid_forced`` raises ``PatchApplicationError``
with ``details = {status: "partial", failures, partial_content}`` when some
hunks applied and others did not.  ``run_difflib_stage`` read that payload
from ``e.args[1]``, which never exists (the exception passes only its message
to ``Exception``), so the partial result was dropped, the fallback applier
lost the status, and every hunk was reported failed with the file unchanged.

Driven through the public entry point, as tests/diff_test_cases/
not_matching_context_multipart is.
"""
import os

import pytest

from app.utils.code_util import use_git_to_apply_code_diff
from app.utils.diff_utils.application.patch_apply import apply_diff_with_difflib_hybrid_forced
from app.utils.diff_utils.core.exceptions import PatchApplicationError

ORIGINAL = "".join(f"const value{i} = compute{i}(input{i});\n" for i in range(1, 61))

# Hunks 1 and 3 fit the file only fuzzily: the context line before each
# insertion is indented differently, so system patch and git apply refuse
# them and all three hunks reach the difflib stage.  Hunk 2's context exists
# nowhere in the file.
DIFF = """diff --git a/sample.ts b/sample.ts
--- a/sample.ts
+++ b/sample.ts
@@ -3,6 +3,7 @@
 const value3 = compute3(input3);
 const value4 = compute4(input4);
   const value5 = compute5(input5);
+const first = 'inserted by hunk one';
 const value6 = compute6(input6);
 const value7 = compute7(input7);
 const value8 = compute8(input8);
@@ -28,6 +29,6 @@
 function neverInTheFile(alpha, beta) {
   if (alpha.params) {
     const timestamp = Date.now();
-    const random = Math.random().toString(36);
+    const random = crypto.randomUUID();
     return alpha.params.map(mapper);
   }
@@ -49,6 +50,7 @@
 const value49 = compute49(input49);
 const value50 = compute50(input50);
   const value51 = compute51(input51);
+const third = 'inserted by hunk three';
 const value52 = compute52(input52);
 const value53 = compute53(input53);
 const value54 = compute54(input54);
"""


@pytest.fixture
def target(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_USER_CODEBASE_DIR", str(tmp_path))
    path = tmp_path / "sample.ts"
    path.write_text(ORIGINAL, encoding="utf-8")
    return path


def test_the_applier_reports_a_partial_result_in_details_not_args(target):
    """The contract the pipeline has to read: the payload is ``.details``."""
    with pytest.raises(PatchApplicationError) as caught:
        apply_diff_with_difflib_hybrid_forced(str(target), DIFF, ORIGINAL.splitlines(True), [])
    e = caught.value
    assert len(e.args) == 1                                   # message only
    assert e.details["status"] == "partial"
    assert [f["details"].get("hunk") for f in e.details["failures"]] == [2]
    assert "inserted by hunk one" in e.details["partial_content"]
    assert "inserted by hunk three" in e.details["partial_content"]


def test_hunks_that_fit_are_written_when_another_hunk_cannot_be_placed(target):
    result = use_git_to_apply_code_diff(DIFF, str(target))
    written = target.read_text(encoding="utf-8")
    lines = written.splitlines()
    # Hunks 1 and 3 landed, each once and where its context is.
    assert lines.count("const first = 'inserted by hunk one';") == 1
    assert lines.count("const third = 'inserted by hunk three';") == 1
    assert lines[lines.index("const first = 'inserted by hunk one';") - 1] == "const value5 = compute5(input5);"
    assert lines[lines.index("const third = 'inserted by hunk three';") + 1] == "const value52 = compute52(input52);"
    # Hunk 2 changed nothing: the rest is the original, line for line.
    assert "randomUUID" not in written and "neverInTheFile" not in written
    assert [l for l in lines if "inserted by hunk" not in l] == ORIGINAL.splitlines()
    # And the report says which hunk failed, so the caller can regenerate it.
    assert result["status"] == "partial"
    # All three were decided by the difflib stage (the seam under test).
    assert {k: v["stage"] for k, v in result["hunk_statuses"].items()} == \
        {"1": "difflib", "2": "difflib", "3": "difflib"}
    assert result["changes_written"] is True
    assert sorted(result["details"]["succeeded"]) == [1, 3]
    assert result["details"]["failed"] == [2]


def test_a_diff_with_no_hunk_that_fits_still_writes_nothing(target):
    """The other side: nothing placed is an error, not a partial."""
    only_bad = DIFF.split("@@ -28,6")[0].split("@@ -3,6")[0] + "@@ -28,6" + \
        DIFF.split("@@ -28,6")[1].split("@@ -49,6")[0]
    result = use_git_to_apply_code_diff(only_bad, str(target))
    assert target.read_text(encoding="utf-8") == ORIGINAL
    assert result["status"] == "error"
    assert result["changes_written"] is False
    assert os.path.getsize(target) == len(ORIGINAL)
