"""task_run_read reads run records off the event loop.

Stall reports of 2026-12-18 (18:08 and 18:47): the tool listed a project's
runs inside ``execute``, on the loop.  ``TaskRunStorage.list`` reads and
validates every run record of the project, so the server served nobody for
the length of that listing.
"""
import threading

import pytest

from tests.test_task_run_read_tool import env  # noqa: F401 -- fixture


@pytest.mark.asyncio
async def test_listing_runs_does_not_run_on_the_loop(env, monkeypatch):  # noqa: F811
    from app.mcp.tools.task_run_read import TaskRunReadTool
    from app.utils import task_run_read as trr

    seen = []
    real = trr.list_runs

    def spy(storage, **kwargs):
        seen.append(threading.current_thread() is threading.main_thread())
        return real(storage, **kwargs)

    monkeypatch.setattr(trr, "list_runs", spy)
    out = await TaskRunReadTool().execute()
    assert not out.get("error"), out
    assert seen == [False]                 # called once, not on the loop's thread


@pytest.mark.asyncio
async def test_reading_one_run_does_not_run_on_the_loop(env, monkeypatch):  # noqa: F811
    from app.mcp.tools.task_run_read import TaskRunReadTool
    from app.storage.task_runs import TaskRunStorage
    from app.utils import task_run_read as trr

    listed = await TaskRunReadTool().execute()
    run_id = listed["runs"][0]["run_id"]   # the fixture's run

    seen = {}
    real_get, real_sum = TaskRunStorage.get, trr.summarize_run

    def get(self, rid):
        seen["get"] = threading.current_thread() is threading.main_thread()
        return real_get(self, rid)

    def summarize(*a, **k):
        seen["summarize"] = threading.current_thread() is threading.main_thread()
        return real_sum(*a, **k)

    monkeypatch.setattr(TaskRunStorage, "get", get)
    monkeypatch.setattr(trr, "summarize_run", summarize)
    out = await TaskRunReadTool().execute(run_id=run_id)
    assert out.get("run_id") == run_id or not out.get("error"), out
    assert seen == {"get": False, "summarize": False}
