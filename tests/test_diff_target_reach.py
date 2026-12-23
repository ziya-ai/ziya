"""A diff for a file the Apply button cannot reach.

Observed 2026-12-16 (a user's exported conversation): the project root was
one directory and the file to change was in a Brazil workspace elsewhere on
disk.  The model knew ("the file sits outside the project root") and still
emitted two apply-able diff fences, then built patch files in /tmp for the
user to apply by hand, never saying the Apply button could not work.

Three seams are pinned here:

* the validator applies the containment rule /api/apply-changes enforces,
  so an out-of-project target is rejected when the diff is emitted, not at
  the click;
* the session-context prompt states that rule up front, with the external
  folders that extend it;
* an absolute path under /local/home (cloud-desktop home directories)
  survives the a/ b/ header round-trip.
"""

import datetime

import pytest

from app.context import get_project_root_or_none, set_project_root
from app.services import folder_service
from app.utils.diff_utils.parsing.diff_parser import (
    extract_target_file_from_diff,
    restore_leading_slash,
)
from app.utils.diff_utils.validation.pipeline_validator import (
    validate_diff_with_full_pipeline,
)
from app.utils.diff_validation_hook import DiffValidationHook
from app.utils.session_context_prompt import build_session_context_section

BODY = "int delta = 500;\nint kvDelta = 4000;\nint other = 1;\n"
NOW = datetime.datetime(2026, 1, 2, 3, 4, 5,
                        tzinfo=datetime.timezone(datetime.timedelta(hours=-7)))


def _patch(abs_path):
    rel = str(abs_path).lstrip("/")
    return (
        f"diff --git a/{rel} b/{rel}\n--- a/{rel}\n+++ b/{rel}\n"
        "@@ -1,3 +1,3 @@\n int delta = 500;\n-int kvDelta = 4000;\n+int kvDelta = 5000;\n int other = 1;\n"
    )


@pytest.fixture
def elsewhere(tmp_path, monkeypatch):
    """proj/ is the project root; ws/pkg/hal.cpp exists outside it."""
    proj = tmp_path / "proj"
    proj.mkdir()
    pkg = tmp_path / "ws" / "pkg"
    pkg.mkdir(parents=True)
    target = pkg / "hal.cpp"
    target.write_text(BODY)
    monkeypatch.setattr(folder_service, "_explicit_external_paths", set())
    saved = get_project_root_or_none()
    set_project_root(str(proj))
    try:
        yield proj, pkg, target
    finally:
        set_project_root(saved)


def test_the_diff_names_the_absolute_target(elsewhere):
    # Precondition for the tests below: the header round-trip yields the
    # absolute path, so the validator is looking at the file outside.
    _proj, _pkg, target = elsewhere
    assert extract_target_file_from_diff(_patch(target)) == str(target)


def test_validator_rejects_an_existing_file_outside_the_project(elsewhere):
    proj, _pkg, target = elsewhere
    res = validate_diff_with_full_pipeline(_patch(target))
    assert res["status"] == "error" and res["can_apply"] is False
    fb = res["model_feedback"]
    assert "outside the project" in fb
    assert str(proj) in fb and str(target) in fb
    assert "Do not re-emit" in fb
    assert "does not exist" not in fb      # the file is there; that is not the reason
    assert target.read_text() == BODY


def test_validator_accepts_the_same_diff_once_the_folder_is_added(elsewhere):
    _proj, pkg, target = elsewhere
    folder_service._explicit_external_paths.add(str(pkg))
    res = validate_diff_with_full_pipeline(_patch(target))
    assert res["status"] == "success", res["model_feedback"]
    assert res["can_apply"] is True
    assert target.read_text() == BODY      # validation is a dry run


def test_hook_passes_the_reason_to_the_model(elsewhere):
    _proj, _pkg, target = elsewhere
    hook = DiffValidationHook(enabled=True, auto_regenerate=True)
    fence = "```diff\n" + _patch(target) + "```\n"
    feedback = hook.validate_and_enhance(fence, model_messages=[], send_event=None)
    assert feedback is not None and "outside the project" in feedback
    assert hook.successful_diffs == []


def test_in_project_diff_is_unaffected(elsewhere):
    proj, _pkg, _target = elsewhere
    (proj / "hal.cpp").write_text(BODY)
    diff = _patch("hal.cpp")
    res = validate_diff_with_full_pipeline(diff)
    assert res["status"] == "success", res["model_feedback"]


class TestPromptStatesTheRule:
    @pytest.fixture(autouse=True)
    def _policy(self, monkeypatch):
        monkeypatch.setattr(
            "app.config.write_policy.effective_policy_for_root",
            lambda _root="": {"safe_write_paths": [".ziya/"], "allowed_write_patterns": [],
                              "direct_write_mode": "none"},
        )
        monkeypatch.setattr(folder_service, "_explicit_external_paths", set())

    def test_names_the_root_and_the_refusal(self):
        out = build_session_context_section(project_root="/work/proj", now=NOW)
        section = out.split("### Where a change can land", 1)[1].split("\n###", 1)[0]
        assert "`/work/proj`" in section
        assert "can be read but not changed" in section
        assert "Say so BEFORE proposing the change" in section
        assert "external path" in section
        assert "It also applies under" not in section

    def test_lists_added_external_folders(self):
        folder_service._explicit_external_paths.add("/ws/PMAC1/src/pkg")
        out = build_session_context_section(project_root="/work/proj", now=NOW)
        section = out.split("### Where a change can land", 1)[1].split("\n###", 1)[0]
        assert "It also applies under" in section
        assert "`/ws/PMAC1/src/pkg`" in section

    def test_absent_without_a_project_root(self):
        out = build_session_context_section(project_root=None, now=NOW)
        assert "Where a change can land" not in out


class TestCloudDesktopHome:
    def test_local_home_is_absolute(self):
        p = "local/home/someone/workplace/T1/src/Pkg/a.cc"
        assert restore_leading_slash(p) == "/" + p
        diff = f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-a\n+b\n"
        assert extract_target_file_from_diff(diff) == "/" + p

    def test_a_project_local_directory_stays_relative(self):
        assert restore_leading_slash("local/config.yaml") == "local/config.yaml"
        assert restore_leading_slash("local/homepage/a.js") == "local/homepage/a.js"
