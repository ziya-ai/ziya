"""GET /api/default-included-folders: one walk per project root at a time,
on its own small pool, with a time budget.

Stall reports of 2026-12-05 ("default executor did not start a job for 4s"):
20 of the server's 22 default-executor threads, 10 in an earlier report,
were inside ``os.walk`` under ``collect_documentation_file_keys``.  Each
page load and project switch asks for the walk again and nothing joined a
request to a walk already running for the same root.  The walk had no bound:
over a project rooted at a directory of many repositories it had not
finished after 45 s on an idle machine (2,032 of 3,102 directories read,
nearly all of the time in ignore-rule matching).  A walk on
``asyncio.to_thread`` cannot
be cancelled, so each request kept a default-executor worker until its walk
ended, and everything else that uses ``asyncio.to_thread`` waited.
"""
import asyncio
import os
import threading
import time
import types
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.routes import folder_routes as fr
from app.services import folder_service


@pytest.fixture
def walk(monkeypatch):
    """A slow stand-in for the walk; records every call it gets."""
    calls = []
    live = {"now": 0, "peak": 0}
    guard = threading.Lock()

    def slow_walk(root, **kwargs):
        with guard:
            live["now"] += 1
            live["peak"] = max(live["peak"], live["now"])
            calls.append({"root": root, "kwargs": kwargs,
                          "thread": threading.current_thread().name})
        time.sleep(0.2)
        with guard:
            live["now"] -= 1
        return [f"{os.path.basename(root)}/AGENTS.md"]

    monkeypatch.setattr(fr, "_collect_documentation_file_keys", slow_walk)
    return calls, live


def _roots(tmp_path, n):
    out = []
    for i in range(n):
        d = tmp_path / f"p{i}"
        d.mkdir()
        out.append(str(d))
    return out


async def test_requests_for_one_root_share_one_walk(walk, tmp_path):
    calls, _live = walk
    results = await asyncio.gather(*[
        fr.get_default_included_folders(project_path=str(tmp_path)) for _ in range(20)])
    assert len(calls) == 1                       # 20 on the unpatched handler
    assert calls[0]["root"] == str(tmp_path)
    want = {"defaultIncludedFolders": [f"{tmp_path.name}/AGENTS.md"]}
    assert results == [want] * 20
    # Each caller has its own list.
    results[0]["defaultIncludedFolders"].append("x")
    assert results[1] == want


async def test_a_finished_walk_is_not_reused(walk, tmp_path):
    calls, _live = walk
    first = await fr.get_default_included_folders(project_path=str(tmp_path))
    second = await fr.get_default_included_folders(project_path=str(tmp_path))
    assert first == second and len(calls) == 2
    assert fr._doc_walks == {}


async def test_walks_for_different_roots_run_two_at_a_time_on_their_own_pool(walk, tmp_path):
    calls, live = walk
    roots = _roots(tmp_path, 6)
    results = await asyncio.gather(*[
        fr.get_default_included_folders(project_path=r) for r in roots])
    assert sorted(c["root"] for c in calls) == sorted(roots)        # every walk ran
    assert [r["defaultIncludedFolders"] for r in results] == [
        [f"{os.path.basename(r)}/AGENTS.md"] for r in roots]
    assert live["peak"] == 2                                        # 6 on the unpatched handler
    assert all(c["thread"].startswith("ziya-doc-walk") for c in calls)


async def test_the_default_executor_stays_free_while_walks_are_queued(walk, tmp_path):
    """The reported symptom, at small scale: with walks outstanding for more
    roots than the default executor has threads, a ``to_thread`` job still
    starts at once."""
    calls, _live = walk
    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="default")
    loop.set_default_executor(pool)
    try:
        pending = [asyncio.ensure_future(fr.get_default_included_folders(project_path=r))
                   for r in _roots(tmp_path, 6)]
        await asyncio.sleep(0.05)                # the walks have started
        began = time.monotonic()
        assert await asyncio.wait_for(asyncio.to_thread(lambda: "ran"), 5) == "ran"
        waited = time.monotonic() - began
        await asyncio.gather(*pending)
    finally:
        pool.shutdown(wait=False)
    assert len(calls) == 6
    assert waited < 0.15, f"a to_thread job waited {waited:.2f}s behind documentation walks"


async def test_a_cancelled_request_leaves_the_walk_to_the_others(walk, tmp_path):
    calls, _live = walk
    first = asyncio.ensure_future(fr.get_default_included_folders(project_path=str(tmp_path)))
    second = asyncio.ensure_future(fr.get_default_included_folders(project_path=str(tmp_path)))
    await asyncio.sleep(0.05)
    first.cancel()
    assert await second == {"defaultIncludedFolders": [f"{tmp_path.name}/AGENTS.md"]}
    with pytest.raises(asyncio.CancelledError):
        await first
    assert len(calls) == 1


async def test_the_route_gives_the_walk_a_time_budget(walk, tmp_path):
    calls, _live = walk
    await fr.get_default_included_folders(project_path=str(tmp_path))
    kwargs = calls[0]["kwargs"]
    assert kwargs["deadline_s"] == fr.DOC_WALK_BUDGET_S > 0
    assert kwargs["readme_root_only"] is True and kwargs["is_inside_workspace"] is True


# ── the budget, in the collector ──────────────────────────────────────────

@pytest.fixture
def tree(tmp_path, monkeypatch):
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("ZIYA_INCLUDE_DIRS", raising=False)
    monkeypatch.delenv("ZIYA_INCLUDE_ONLY_DIRS", raising=False)
    root = tmp_path / "project"
    for name in ("AGENTS.md", "README.md", "a/AGENTS.md", "a/b/AGENTS.md",
                 "c/AGENTS.md", "d/e/AGENTS.md"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("guidance\n")
    return root


def test_the_walk_stops_at_its_deadline_and_keeps_what_it_found(tree, monkeypatch):
    root = str(tree)
    full = folder_service.collect_documentation_file_keys(root, True, root, readme_root_only=True)
    assert set(full) == {"AGENTS.md", "README.md", "a/AGENTS.md", "a/b/AGENTS.md",
                         "c/AGENTS.md", "d/e/AGENTS.md"}
    # A deadline that is not reached changes nothing.
    assert set(folder_service.collect_documentation_file_keys(
        root, True, root, readme_root_only=True, deadline_s=600)) == set(full)

    ticks = iter(range(1000))                   # one second per reading of the clock
    monkeypatch.setattr(folder_service, "time",
                        types.SimpleNamespace(monotonic=lambda: float(next(ticks))))
    cut = folder_service.collect_documentation_file_keys(
        root, True, root, readme_root_only=True, deadline_s=2.5)
    # The project's own directory is always read; the walk ended early.
    assert {"AGENTS.md", "README.md"} <= set(cut) < set(full)
    assert 1 <= next(ticks) <= 5                # it stopped reading the clock, too
