"""
Skill discovery must not run on the event loop — remaining call sites.

Companion to tests/test_task_skill_load_off_loop.py (Task blocks).  The
same stall (2026-11-20 watchdog capture: loop held > 4 s inside
``SkillStorage.__init__ -> discover_all_skills -> count_tokens``) was
reachable from three more coroutines:

  * ``DelegateManager._create_delegate_stream`` — a delegate with a skill
  * ``api.task_cards._launch_run_for_card`` — environment preflight
  * ``GetSkillDetailsTool.execute`` — file-discovered skill lookup

Each test drives the real coroutine, records the thread the slow call ran
on, and checks its result still reaches the consumer.
"""

import asyncio
import json
import threading
import time
from unittest.mock import patch

import pytest

from app.models.task_card import Block, TaskCardCreate
from app.storage.task_cards import TaskCardStorage


# ── delegate stream ─────────────────────────────────────────────────────

class _Stop(Exception):
    """Ends the delegate stream right after the prompt is assembled."""


def test_delegate_skill_prompt_resolves_off_the_loop(tmp_path):
    from app.agents import delegate_manager as dm
    from app.models.delegate import DelegateSpec

    calls, captured, seen = [], {}, {}

    def resolver(project_dir, skill_id, project_root):
        calls.append((threading.get_ident(), project_dir, skill_id, project_root))
        return "[Active Skill: M]\nUNIQUE-DELEGATE-SKILL-4410"

    def fake_build(**kwargs):
        captured.update(kwargs)
        raise _Stop()

    mgr = object.__new__(dm.DelegateManager)
    mgr.project_dir = tmp_path / "meta"
    spec = DelegateSpec(delegate_id="d1", name="D", skill_id="some-skill",
                        project_root=str(tmp_path))

    async def main():
        seen["loop_thread"] = threading.get_ident()
        with pytest.raises(_Stop):
            async for _ in mgr._create_delegate_stream(
                    spec, [{"content": "q"}], "plan-1"):
                pass

    with patch.object(dm, "ziya_env", return_value="bedrock"), \
         patch("app.streaming_tool_executor.StreamingToolExecutor"), \
         patch("app.agents.models.ModelManager.get_state", return_value={}), \
         patch("app.server.build_messages_for_streaming", fake_build), \
         patch.object(dm, "_resolve_delegate_skill_prompt", resolver):
        asyncio.run(main())

    assert len(calls) == 1, calls
    ident, project_dir, skill_id, project_root = calls[0]
    assert (project_dir, skill_id, project_root) == (
        tmp_path / "meta", "some-skill", str(tmp_path))
    assert ident != seen["loop_thread"], "skill resolved on the event loop thread"
    assert "UNIQUE-DELEGATE-SKILL-4410" in captured.get("system_prompt_addition", "")


def test_delegate_skill_resolver_finds_a_file_skill(tmp_path):
    # The extracted helper itself: same lookup the inline code did.
    from app.agents import delegate_manager as dm
    d = tmp_path / "repo" / ".ziya" / "skills" / "loop-probe"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: loop-probe\ndescription: d\n---\nPROBE-BODY-9172\n")
    from app.services.skill_discovery import discover_all_skills
    from app.services.token_service import TokenService
    sid = next(s.id for s in discover_all_skills(
        str(tmp_path / "repo"), TokenService(), load_body=False)
        if s.name == "loop-probe")
    out = dm._resolve_delegate_skill_prompt(
        tmp_path / "meta", sid, str(tmp_path / "repo"))
    assert out.startswith("[Active Skill: loop-probe]\n")
    assert "PROBE-BODY-9172" in out
    assert dm._resolve_delegate_skill_prompt(
        tmp_path / "meta", "no-such-skill", str(tmp_path / "repo")) == ""


# ── task card launch preflight ──────────────────────────────────────────

def _project(tmp_path):
    work = tmp_path / "repo"
    work.mkdir()
    home = tmp_path / ".ziya"
    pid = "proj-preflight-loop"
    pdir = home / "projects" / pid
    (pdir / "chats").mkdir(parents=True)
    now = int(time.time() * 1000)
    (pdir / "project.json").write_text(json.dumps({
        "id": pid, "name": "P", "path": str(work),
        "settings": {"defaultContextIds": [], "defaultSkillIds": []},
        "createdAt": now, "lastAccessedAt": now}))
    card = TaskCardStorage(pdir).create(TaskCardCreate(
        name="c", root=Block(block_type="task", id="t", name="t",
                             instructions="x")))
    return home, pid, pdir, card.id


def test_launch_preflight_runs_off_the_loop(tmp_path):
    from app.api import task_cards as tc
    from app.utils import task_card_preflight as pf
    home, pid, pdir, cid = _project(tmp_path)
    calls, seen, launched = [], {}, []
    real = pf.run_preflight

    def spy(card, **kw):
        calls.append((threading.get_ident(), kw.get("project_id")))
        return real(card, **kw)

    async def main():
        seen["loop_thread"] = threading.get_ident()
        await tc._launch_run_for_card(project_id=pid, card_id=cid)

    with patch.dict("os.environ", {"ZIYA_SKIP_CARD_VALIDATION": "1"}), \
         patch("app.api.task_cards.get_project_dir", return_value=pdir), \
         patch("app.api.task_cards.get_ziya_home", return_value=home), \
         patch("app.utils.paths.get_ziya_home", return_value=home), \
         patch("app.agents.run_driver.start_run", new=launched.append), \
         patch.object(pf, "run_preflight", spy):
        asyncio.run(main())

    assert len(calls) == 1 and calls[0][1] == pid, calls
    assert calls[0][0] != seen["loop_thread"], (
        "run_preflight ran on the event loop thread")
    # The launch still proceeds past the preflight.
    assert len(launched) == 1


# ── get_skill_details ───────────────────────────────────────────────────

def test_get_skill_details_discovers_off_the_loop(tmp_path, monkeypatch):
    from app.mcp.tools.skill_tools import GetSkillDetailsTool
    from app.services import skill_discovery as sd
    d = tmp_path / ".ziya" / "skills" / "loop-probe"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: loop-probe\ndescription: d\n---\nPROBE-BODY-5586\n")
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    calls, seen = [], {}
    real = sd.discover_all_skills

    def spy(*a, **kw):
        calls.append(threading.get_ident())
        return real(*a, **kw)

    async def main():
        seen["loop_thread"] = threading.get_ident()
        return await GetSkillDetailsTool().execute(
            skill_name="loop-probe", _workspace_path=str(tmp_path))

    with patch.object(sd, "discover_all_skills", spy):
        result = asyncio.run(main())

    assert calls, "file discovery never ran"
    assert all(i != seen["loop_thread"] for i in calls), (
        "discover_all_skills ran on the event loop thread")
    assert "PROBE-BODY-5586" in result.get("content", ""), result
