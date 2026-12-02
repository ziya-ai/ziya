"""
Skill resolution for a Task block must not run on the event loop.

Stall-watchdog capture (2026-11-20): the event loop made no callback for
over 4 s while ``execute_task_block`` sat in
``_load_skill_prompts -> SkillStorage.__init__ -> _ensure_built_in_skills
-> list -> discover_all_skills -> _skill_from_dir -> count_tokens``.
Constructing ``SkillStorage`` scans every skill root and tokenizes every
SKILL.md body; done inline in a coroutine, that froze every other stream
and request the server was handling.

The test drives the real ``execute_task_block`` and records which thread
``_load_skill_prompts`` ran on.
"""

import asyncio
import threading
from unittest.mock import patch

from app.agents import task_executor
from app.models.task_card import Block, TaskScope


class _OneShotExecutor:
    def __init__(self, *args, **kwargs):
        pass

    async def stream_with_tools(self, messages, tools=None,
                                project_root=None, **_):
        yield {"type": "text", "content": "done"}


def _run(tmp_path, loader):
    block = Block(block_type="task", id="b-skill", name="T",
                  instructions="do it",
                  scope=TaskScope(skills=["some-skill"]))
    seen = {}

    async def main():
        seen["loop_thread"] = threading.get_ident()
        try:
            await task_executor.execute_task_block(
                block, project_root=str(tmp_path), project_id="proj-1",
            )
        except task_executor.TaskExecutorError:
            # The outcome of the stubbed stream is not under test; only
            # where the skill load ran.
            pass

    with patch("app.streaming_tool_executor.StreamingToolExecutor",
               _OneShotExecutor), \
         patch("app.agents.models.ModelManager.get_state",
               return_value={"aws_region": "us-east-1",
                             "aws_profile": "x", "current_model": "f"}), \
         patch("app.mcp.enhanced_tools.create_secure_mcp_tools",
               return_value=[]), \
         patch.object(task_executor, "_load_skill_prompts", loader):
        asyncio.run(main())
    return seen


def test_skill_prompts_load_off_the_event_loop_thread(tmp_path):
    calls = []

    def loader(project_id, skill_ids, project_root=None):
        calls.append((threading.get_ident(), project_id, list(skill_ids),
                      project_root))
        return ["[Active Skill: X]\nbody"], []

    seen = _run(tmp_path, loader)

    # Positive: the path ran, with the scope's skills and the code root.
    assert len(calls) == 1, calls
    ident, project_id, skill_ids, project_root = calls[0]
    assert project_id == "proj-1"
    assert skill_ids == ["some-skill"]
    assert project_root
    # The defect: same thread as the loop means the loop was blocked.
    assert ident != seen["loop_thread"], (
        "_load_skill_prompts ran on the event loop thread"
    )


def test_loaded_skill_prompt_still_reaches_the_system_message(tmp_path):
    captured = {}

    class _Capture(_OneShotExecutor):
        async def stream_with_tools(self, messages, tools=None,
                                    project_root=None, **_):
            captured["system"] = str(getattr(messages[0], "content", messages[0]))
            yield {"type": "text", "content": "done"}

    def loader(project_id, skill_ids, project_root=None):
        return ["[Active Skill: Marker]\nUNIQUE-SKILL-BODY-7731"], []

    with patch("app.streaming_tool_executor.StreamingToolExecutor", _Capture):
        # _run patches the executor too; patch order makes _run's win, so
        # drive directly here.
        block = Block(block_type="task", id="b-skill2", name="T",
                      instructions="do it",
                      scope=TaskScope(skills=["some-skill"]))

        async def main():
            try:
                await task_executor.execute_task_block(
                    block, project_root=str(tmp_path), project_id="proj-1",
                )
            except task_executor.TaskExecutorError:
                pass

        with patch("app.agents.models.ModelManager.get_state",
                   return_value={"aws_region": "us-east-1",
                                 "aws_profile": "x", "current_model": "f"}), \
             patch("app.mcp.enhanced_tools.create_secure_mcp_tools",
                   return_value=[]), \
             patch.object(task_executor, "_load_skill_prompts", loader):
            asyncio.run(main())

    assert "UNIQUE-SKILL-BODY-7731" in captured.get("system", ""), captured
