"""An unattended turn's overflow plan is applied off the event loop.

Stall report of 2026-12-05 ("event loop did not run a callback within 4s"):
the loop was inside ``overflow_unattended._recover -> _apply ->
overflow_tool_move.apply -> bench.collect_items -> SkillStorage ->
discover_all_skills -> parse_skill_md`` (a file read).  ``_recover`` awaited
the record on a worker thread and then called ``_apply`` directly; applying
a plan reads every skill file, writes bench placements under a file lock
and rewrites the chat record.
"""
import asyncio
import threading
import time

from app.utils import overflow_collect
from app.utils import overflow_unattended as ou


async def test_the_plan_is_applied_on_a_worker_thread_and_its_result_returned(monkeypatch):
    record = {"outcome": "applied", "steps": [{"kind": "fold"}], "attempts": [{"tokens": 1200}],
              "limit": 1000}
    monkeypatch.setattr(ou, "enabled", lambda: True)
    monkeypatch.setattr(overflow_collect, "record_for", lambda *a, **k: record)
    conversation = [{"role": "user", "content": "q"}]
    seen = {}

    def slow_apply(conversation_id, conv, system_content, rec, iteration,
                   project_root, all_tools, tools):
        seen.update(thread=threading.get_ident(), conversation_id=conversation_id, conv=conv,
                    system_content=system_content, rec=rec, iteration=iteration,
                    project_root=project_root, all_tools=all_tools, tools=tools)
        time.sleep(0.3)                           # file reads, a file lock, a record rewrite
        conv.append({"role": "user", "content": "notice"})
        return {"action": "resume", "system_content": "trimmed", "retool": True,
                "record": rec, "line": "line"}

    monkeypatch.setattr(ou, "_apply", slow_apply)

    ticks = 0
    stop = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.01)

    t = asyncio.ensure_future(ticker())
    out = await ou.recover("conv-1", conversation, 3, "prompt is too long",
                           system_content="system", project_root="/proj",
                           all_tools=["a"], tools=["t"], server_turn=True)
    stop.set()
    await t

    # The plan was applied with what the turn holds, and its result came back.
    assert out == {"action": "resume", "system_content": "trimmed", "retool": True,
                   "record": record, "line": "line"}
    assert seen["conv"] is conversation and conversation[-1]["content"] == "notice"
    assert (seen["conversation_id"], seen["system_content"], seen["iteration"],
            seen["project_root"], seen["all_tools"], seen["tools"]) == (
        "conv-1", "system", 3, "/proj", ["a"], ["t"])
    # Off the loop, which kept running meanwhile.
    assert seen["thread"] != threading.get_ident()
    assert ticks >= 10, f"the loop ran {ticks} time(s) during a 0.3 s apply"


async def test_a_turn_a_person_sent_is_still_left_alone(monkeypatch):
    monkeypatch.setattr(ou, "enabled", lambda: True)
    monkeypatch.setattr(ou, "_apply", lambda *a: (_ for _ in ()).throw(AssertionError("applied")))
    assert await ou.recover("conv-1", [], 1, "too long", server_turn=False) is None
