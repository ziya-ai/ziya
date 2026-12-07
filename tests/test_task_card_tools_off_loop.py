"""The Task Card tools do their storage work off the event loop (seventh
stall report of 2026-12-06: the loop was in task_card_stage -> create ->
prune_stale_drafts, reading every card and binding of the project).
"""
import asyncio
import threading

import pytest

from app.mcp.tools import task_card_tools as tct
from app.mcp.tools.task_card_stage import TaskCardStageTool

ROOT = {"block_type": "task", "name": "t", "instructions": "do it"}

CASES = [
    (TaskCardStageTool, {"root": ROOT, "name": "n"}),
    (tct.TaskCardListTool, {}),
    (tct.TaskCardReadTool, {"card_id": "x"}),
    (tct.TaskCardWriteTool, {"card_id": "x", "name": "n"}),
    (tct.TaskCardValidateTool, {"card_id": "x"}),
]


@pytest.mark.parametrize("tool,kwargs", CASES, ids=[c[0].__name__ for c in CASES])
def test_storage_is_resolved_off_the_event_loop(monkeypatch, tool, kwargs):
    seen = []

    def probe():
        seen.append(threading.current_thread())
        return {"ok": False, "error": "probe"}

    monkeypatch.setattr(tct, "_resolve_card_storage", probe)

    async def main():
        return await tool().execute(**kwargs), threading.current_thread()

    out, loop_thread = asyncio.run(main())
    assert seen, out                                   # control: the body reached storage
    assert all(t is not loop_thread for t in seen)
    assert out.get("error") is True and "probe" in str(out.get("message"))
