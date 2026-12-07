"""Background scans give the event loop its turn (app/utils/background_pace.py).

Stall report of 2026-12-06 (the second report): the loop ran no callback for
4 s while MCP servers were being started.  Its thread was shown entering
logging's after-fork hook just after uv_spawn returned, but the spawn takes
1-2 ms here.  The GIL was the wait: json.loads holds it for a whole parse,
and the startup warm-up thread was parsing every chat (459 MB, up to 24 MB
each).  The loop thread got the GIL for one switch interval per parse, so
the few ms of Python in each of 13 ready connect() steps took seconds.
"""
import asyncio
import contextlib
import json
import sys
import threading
import time
from pathlib import Path

import pytest

from app.utils import background_pace as bp


def _blob(mb):
    n = int(mb * 1024 * 1024 // 230)
    return json.dumps({"messages": [{"role": "assistant", "content": "x" * 200, "n": i}
                                    for i in range(n)]})


@pytest.fixture
def sleeps(monkeypatch):
    """Each pause, with the file of the reader that parsed."""
    seen = []

    def record(seconds):
        seen.append((seconds, Path(sys._getframe(2).f_code.co_filename).name))

    monkeypatch.setattr(bp, "_sleep", record)
    return seen


def test_a_paced_thread_pauses_after_a_large_parse_and_only_then(sleeps):
    blob = _blob(8)
    assert bp.loads(blob)["messages"]            # unpaced: parsed, no pause
    assert sleeps == []
    with bp.paced():
        assert bp.is_paced()
        assert bp.loads(blob)["messages"]
        assert bp.loads('{"small": 1}') == {"small": 1}   # shorter than a switch interval
    assert not bp.is_paced()
    assert len(sleeps) == 1
    assert 0 < sleeps[0][0] <= bp.MAX_PAUSE_S


def test_pacing_belongs_to_the_thread_that_asked_for_it(sleeps):
    blob, other = _blob(8), []
    with bp.paced():
        t = threading.Thread(target=lambda: other.append(bool(bp.loads(blob))))
        t.start()
        t.join()
    assert other == [True] and sleeps == []


def test_the_startup_warmup_paces_every_reader_it_uses(tmp_path, monkeypatch, sleeps):
    from app.storage import chats as chats_mod, global_items as gi
    from app.storage.chats import ChatStorage
    from app.utils import chat_integrity, startup_warmup as sw

    class _Never:
        def is_expired(self, *_a, **_k):
            return False

    monkeypatch.setattr("app.plugins.data_retention.get_retention_enforcer", lambda: _Never())
    monkeypatch.setattr(bp, "MIN_PARSE_S", 0.0)     # small test files count too
    caches = (chats_mod._summary_cache, gi._summary_cache)
    for c in caches:
        c.clear()
    home = tmp_path / ".ziya"
    for pid in ("p1", "p2"):
        pdir = home / "projects" / pid
        (pdir / "chats").mkdir(parents=True)
        (pdir / "project.json").write_text(json.dumps({
            "id": pid, "name": pid, "path": f"/tmp/{pid}", "createdAt": 1, "lastAccessedAt": 1}))
        (pdir / "chats" / f"c-{pid}.json").write_text(json.dumps({
            "id": f"c-{pid}", "title": "t", "messages": [], "createdAt": 1,
            "lastActiveAt": 1000, "projectId": pid}))
    try:
        sw.start_background_warmup(home, integrity_check=chat_integrity.run_startup_check).join(10)
        readers = {name for _, name in sleeps}
        assert {"base.py", "global_items.py", "chat_integrity.py"} <= readers, readers
        # A request reads on its own thread, and is never paced.
        sleeps.clear()
        for c in caches:
            c.clear()
        assert ChatStorage(home / "projects" / "p1").list_summaries()   # control: it read
        assert sleeps == []
    finally:
        for c in caches:
            c.clear()


def _python_ms(ms):
    end, d = time.perf_counter() + ms / 1000, {}
    while time.perf_counter() < end:
        d[str(len(d) % 1000)] = str(len(d))


def _loop_work_seconds(pace):
    """13 connect-like steps on a loop while a thread parses 16 MB records."""
    blob, stop = _blob(16), threading.Event()

    def parser():
        with (bp.paced() if pace else contextlib.nullcontext()):
            while not stop.is_set():
                bp.loads(blob)

    async def connect_like():
        _python_ms(3)
        await asyncio.sleep(0.02)
        _python_ms(3)

    async def main():
        th = threading.Thread(target=parser, daemon=True)
        th.start()
        await asyncio.sleep(0.1)
        t0 = time.perf_counter()
        await asyncio.gather(*(connect_like() for _ in range(13)))
        took = time.perf_counter() - t0
        stop.set()
        th.join()
        return took

    return asyncio.run(main())


def test_a_paced_parser_leaves_the_loop_its_time():
    unpaced, paced = _loop_work_seconds(False), _loop_work_seconds(True)
    assert paced < 0.6 * unpaced, (paced, unpaced)
