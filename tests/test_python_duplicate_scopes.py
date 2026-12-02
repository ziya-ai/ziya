"""Python duplicate validation respects definition scopes."""
from types import SimpleNamespace

import pytest

from app.utils.diff_utils.language_handlers.python import PythonHandler
from app.utils.diff_utils.pipeline.diff_pipeline import (
    HunkStatus, HunkTracker, PipelineResult, PipelineStage,
)
from app.utils.diff_utils.pipeline.pipeline_manager import _run_language_validation


@pytest.mark.parametrize("kind", ["def", "async def"])
def test_same_named_helpers_in_different_functions_are_allowed(kind):
    first = f"{kind} first():\n    def helper(): pass\n"
    second = f"{kind} second():\n    def helper(): pass\n"
    assert PythonHandler.verify_changes(first, first + second, "probe.py") == (True, None)


def test_helpers_in_separate_methods_and_local_classes_are_allowed():
    old = "class A:\n    def run(self):\n        def helper(): pass\n"
    new = old + (
        "class B:\n    def run(self):\n        def helper(): pass\n"
        "def factory():\n    class A:\n        def run(self): pass\n"
    )
    assert PythonHandler.verify_changes(old, new, "probe.py") == (True, None)


@pytest.mark.parametrize("source,label", [
    ("def f(): pass\ndef f(): return 2\n", "f"),
    ("def outer():\n    def f(): pass\n    def f(): return 2\n", "outer.f"),
    ("class A:\n    def f(self): pass\n    def f(self): return 2\n", "A.f"),
    ("def outer():\n    class A: pass\n    class A: pass\n", "outer.A"),
    ("if condition:\n    def f(): pass\nelse:\n    def f(): return 2\n", "f"),
])
def test_new_same_scope_definitions_are_still_rejected(source, label):
    valid, error = PythonHandler.verify_changes("", source, "probe.py")
    assert not valid and f"{label} (lines " in error


def test_local_class_names_cannot_hide_a_duplicate_method():
    old = (
        "def first():\n    class Worker:\n        def run(self): pass\n"
        "def second():\n    class Worker:\n        def run(self): pass\n"
    )
    new = old.replace(
        "        def run(self): pass",
        "        def run(self): pass\n        def run(self): return 2", 1,
    )
    valid, error = PythonHandler.verify_changes(old, new, "probe.py")
    assert not valid and "first.Worker.run" in error


def test_existing_duplicates_are_not_new_errors_but_growth_is():
    old = "def f(): pass\ndef f(): return 2\n"
    assert PythonHandler.verify_changes(old, old + "\nx = 1\n", "probe.py") == (True, None)
    assert not PythonHandler.verify_changes(old, old + "def f(): return 3\n", "probe.py")[0]


def test_existing_shadowed_parents_keep_separate_body_scopes():
    old = "def outer():\n    def helper(): pass\ndef outer():\n    pass\n"
    new = old.replace("def outer():\n    pass", "def outer():\n    def helper(): pass")
    assert PythonHandler.verify_changes(old, new, "probe.py") == (True, None)


@pytest.mark.parametrize("collision", [False, True])
def test_post_apply_stage_keeps_independent_helpers_but_rolls_back_collision(tmp_path, collision):
    old = "def first():\n    def helper(): pass\n"
    new = (old + "    def helper(): return 2\n" if collision else
           old + "def second():\n    def helper(): pass\n")
    path = tmp_path / "probe.py"
    path.write_text(new)
    tracker = HunkTracker(
        hunk_id=1, hunk_data={}, status=HunkStatus.SUCCEEDED,
        current_stage=PipelineStage.DIFFLIB,
    )
    result = PipelineResult(
        file_path=str(path), original_diff="", hunks={1: tracker}, changes_written=True,
    )
    _run_language_validation(SimpleNamespace(result=result), str(path), old)
    if collision:
        assert path.read_text() == old
        assert tracker.status == HunkStatus.FAILED
        assert tracker.error_details["stage"] == "language_validation"
        assert not result.changes_written
    else:
        assert path.read_text() == new
        assert tracker.status == HunkStatus.SUCCEEDED
        assert result.changes_written and result.error is None


def test_syntax_validation_remains_active():
    valid, error = PythonHandler.verify_changes("", "def broken(:\n", "probe.py")
    assert not valid and "Syntax error" in error
