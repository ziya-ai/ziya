"""Behaviour that a mutation sample showed no test pinned (2026-12-13 audit,
.ziya/audit_1212/J/RESULT.md).  Each test names the line whose mutation
survived the whole suite and asserts what that line decides.
"""
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config.write_policy import WritePolicyManager
from .test_tool_execution import _collect_events, _make_ctx


# --------------------------------------------------------------------------- #
# app/config/write_policy.py
# --------------------------------------------------------------------------- #

def _manager(patterns):
    pm = WritePolicyManager()
    pm._policy = dict(pm._policy, allowed_write_patterns=patterns, safe_write_paths=[])
    return pm


def test_a_comma_separated_pattern_entry_matches_with_a_space_after_the_comma(tmp_path):
    # _check_path: ``pattern = pattern.strip()``.  The settings field stores
    # what the user typed as one entry, and people type "a, b".
    root = str(tmp_path)
    pm = _manager(["*.txt, *.md"])
    assert pm._check_path(os.path.join(root, "notes.txt"), root) is True
    assert pm._check_path(os.path.join(root, "README.md"), root) is True
    # The entry is still a list of patterns, not a wildcard.
    assert pm._check_path(os.path.join(root, "main.py"), root) is False


def test_update_project_policy_repairs_a_project_file_whose_settings_is_null(tmp_path, monkeypatch):
    # update_project_policy: ``data["settings"] = {}`` when it is not a dict.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    pf = tmp_path / ".ziya" / "projects" / "p1" / "project.json"
    pf.parent.mkdir(parents=True)
    pf.write_text(json.dumps({"id": "p1", "settings": None, "name": "kept"}))
    WritePolicyManager().update_project_policy("p1", {"safe_write_paths": ["docs/"]})
    data = WritePolicyManager._read_json_ale_aware(pf)
    assert data["settings"]["writePolicy"] == {"safe_write_paths": ["docs/"]}
    assert data["name"] == "kept"


# --------------------------------------------------------------------------- #
# app/tool_execution.py
# --------------------------------------------------------------------------- #

def _external_ctx(tmp_path, monkeypatch, **overrides):
    monkeypatch.setattr("app.mcp.signing.verify_tool_result", lambda *a: (True, None))
    monkeypatch.setattr("app.mcp.signing.strip_signature_metadata", lambda result: result)
    manager = AsyncMock()
    manager.call_tool.return_value = {"content": [{"type": "text", "text": "probe output text"}]}
    executor = SimpleNamespace(
        _get_tool_header=lambda *a: "probe",
        _infer_syntax_hint=lambda *a: "text",
        _format_tool_result=lambda name, text, args: text,
    )
    defaults = dict(tool_id="toolu_gap", conversation_id="conv_gap", project_root=str(tmp_path),
                    mcp_manager=manager, executor=executor,
                    tool_name="mcp_probe_tool", actual_tool_name="probe_tool", args={"q": "x"})
    defaults.update(overrides)
    return _make_ctx(**defaults), manager


@pytest.mark.asyncio
async def test_an_external_tool_is_called_on_the_server_its_metadata_names(tmp_path, monkeypatch):
    # execute_single_tool: ``target_server_name = tool.metadata.get('server_name')``.
    tools = [SimpleNamespace(name="mcp_other_tool", metadata={"server_name": "wrong"}),
             SimpleNamespace(name="mcp_probe_tool", metadata={"server_name": "probe-server"})]
    ctx, manager = _external_ctx(tmp_path, monkeypatch, all_tools=tools)
    events = await _collect_events(ctx)
    assert any(e["type"] == "tool_result_for_model" for e in events)
    manager.call_tool.assert_awaited_once()
    call = manager.call_tool.await_args
    assert call.args[0] == "probe_tool"
    assert call.kwargs["server_name"] == "probe-server"


@pytest.mark.asyncio
async def test_a_verified_result_is_registered_for_hallucination_detection(tmp_path, monkeypatch):
    # execute_single_tool: ``_fp_text = result_text``.  Without it the
    # registration raises inside a broad except and nothing reports it.
    seen = []
    monkeypatch.setattr("app.hallucination.register_tool_result",
                        lambda **kw: seen.append(kw))
    ctx, _manager_ = _external_ctx(tmp_path, monkeypatch)
    events = await _collect_events(ctx)
    result = next(e for e in events if e["type"] == "tool_result_for_model")
    assert isinstance(result["content"], str) and "probe output text" in result["content"]
    assert len(seen) == 1
    assert seen[0]["conversation_id"] == "conv_gap"
    assert seen[0]["tool_use_id"] == "toolu_gap"
    assert seen[0]["tool_name"] == "probe_tool"
    assert "probe output text" in seen[0]["result_text"]


# --------------------------------------------------------------------------- #
# app/utils/diff_utils/pipeline/pipeline_manager.py
# --------------------------------------------------------------------------- #

def test_a_hunk_difflib_did_not_apply_is_not_reported_as_already_applied(tmp_path, monkeypatch):
    # run_difflib_stage, the "difflib claimed success but nothing changed"
    # branch: ``all_already_applied = False`` for a hunk that is not in the
    # file.  Flipped, the stage reported the unapplied hunk already_applied
    # and the diff a success.
    from app.utils.diff_utils.parsing.diff_parser import parse_unified_diff_exact_plus
    from app.utils.diff_utils.pipeline import pipeline_manager as pm
    from app.utils.diff_utils.pipeline.diff_pipeline import DiffPipeline

    path = tmp_path / "f.py"
    lines = [f"line{i}\n" for i in range(1, 21)]
    path.write_text("".join(lines))
    diff = "--- a/f.py\n+++ b/f.py\n@@ -3,3 +3,4 @@\n line3\n line4\n+inserted\n line5\n"
    entered = []

    def hybrid_raises(*a, **kw):
        raise Exception("forced: neither partial nor already applied")

    def regular_unchanged(*a, **kw):
        entered.append(True)
        return "".join(lines)

    monkeypatch.setattr(pm, "apply_diff_with_difflib_hybrid_forced", hybrid_raises)
    monkeypatch.setattr(pm, "apply_diff_with_difflib", regular_unchanged)
    pipeline = DiffPipeline(str(path), diff)
    pipeline.initialize_hunks(list(parse_unified_diff_exact_plus(diff, str(path))))
    try:
        pm.run_difflib_stage(pipeline, str(path), diff, lines)
    except Exception:  # noqa: BLE001 -- the stage may raise; its record is what is asserted
        pass
    assert entered, "the stage did not reach the regular difflib fallback"
    statuses = {t.status.value for t in pipeline.result.hunks.values()}
    assert "already_applied" not in statuses
    assert not list(pipeline.result.already_applied_hunks)
    assert str(getattr(pipeline.result.status, "value", pipeline.result.status)) != "success"
    assert path.read_text() == "".join(lines)
