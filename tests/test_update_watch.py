"""
Header update chip, server side (app/utils/update_watch.py).

Reported 2026-11-11: an upgrade left a running server on the old version
with nothing telling the user; the first sign was a failed response.  The
watcher must offer the new version and restart into it, and must never
restart while a chat turn, Task Card run or delegate plan is running in
this process -- that would lose the work the restart exists to protect.
"""
import asyncio
import dataclasses
import inspect
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.plugins.interfaces import UpdateInfo, UpdateProvider
from app.utils import update_watch as uw


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    import app.plugins as plugins
    from app.agents import chat_turn_relay, delegate_manager, live_runs
    monkeypatch.setenv("ZIYA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(plugins, "_update_providers", [])
    monkeypatch.setattr(chat_turn_relay, "_turns", {})
    monkeypatch.setattr(live_runs, "_LIVE", {})
    monkeypatch.setattr(delegate_manager, "_instances", {})
    uw._reset_for_tests()
    yield
    uw._reset_for_tests()


def _info(**kw):
    base = dict(installed_version="2.0", running_version="1.0",
                exec_path="/tools/ziya/2.0/bin/ziya",
                argv=["/tools/ziya/2.0/bin/ziya", "--port", "7000"],
                env={"TOOLBOX_TOOL_VERSION": "2.0"})
    base.update(kw)
    return UpdateInfo(**base)


class _Provider(UpdateProvider):
    provider_id = "test"

    def __init__(self, info=None, prepare_ok=True):
        self.info, self.prepare_ok, self.prepared = info, prepare_ok, []

    def check(self):
        return self.info

    def prepare(self, info):
        self.prepared.append(info.installed_version)
        if self.prepare_ok:
            self.info = dataclasses.replace(info, ready=True)
        return self.prepare_ok


class _Server:
    def __init__(self):
        self.should_exit = False
        self.config = SimpleNamespace(timeout_graceful_shutdown=None)


def _setup(provider):
    from app.plugins import register_update_provider
    register_update_provider(provider)
    server = _Server()
    uw.set_server(server)
    return server


def _tick():
    asyncio.run(uw.tick())


def test_requested_restart_waits_for_a_running_chat_turn():
    from app.agents import chat_turn_relay as relay
    server = _setup(_Provider(_info()))
    turn = relay._Turn("conv-1", None)
    relay._turns["conv-1"] = turn
    uw.request_restart()
    _tick()
    assert server.should_exit is False
    assert uw.status()["busy"] == [{"kind": "chat", "id": "conv-1"}]
    turn.done = True
    _tick()
    assert server.should_exit is True                       # positive control
    assert server.config.timeout_graceful_shutdown == uw.SHUTDOWN_GRACE_SECONDS
    assert uw.status()["restarting"] is True


def test_task_runs_and_delegate_plans_count_as_busy(monkeypatch):
    from app.agents import delegate_manager, live_runs

    async def busy_while_a_run_is_live():
        task = asyncio.create_task(asyncio.sleep(30))
        live_runs.register("run-1", task)
        try:
            return uw.busy_items()
        finally:
            task.cancel()
            live_runs.unregister("run-1")

    assert asyncio.run(busy_while_a_run_is_live()) == [{"kind": "task_run", "id": "run-1"}]
    mgr = SimpleNamespace(_running={"plan-1": {"d1"}, "plan-2": set()})
    monkeypatch.setattr(delegate_manager, "_instances", {"p": mgr})
    assert uw.busy_items() == [{"kind": "delegates", "id": "plan-1"}]


def test_restart_execs_the_new_version_once_the_server_has_stopped(monkeypatch):
    calls = []
    monkeypatch.setattr(uw.os, "execve", lambda path, argv, env: calls.append((path, argv, env)))
    monkeypatch.setenv("ZIYA_AUTH_CHECKED", "true")
    monkeypatch.setenv("ZIYA_PORT", "7000")
    _setup(_Provider(_info()))
    uw.exec_if_pending()
    assert calls == []                                      # nothing begun yet
    uw.request_restart()
    _tick()
    uw.exec_if_pending()
    [(path, argv, env)] = calls
    assert path == "/tools/ziya/2.0/bin/ziya" and argv[1:] == ["--port", "7000"]
    assert env["TOOLBOX_TOOL_VERSION"] == "2.0" and env["ZIYA_PORT"] == "7000"
    assert "ZIYA_AUTH_CHECKED" not in env


def test_auto_restart_needs_the_pref_and_a_quiet_period(monkeypatch):
    server = _setup(_Provider(_info()))
    _tick()
    assert server.should_exit is False                      # not asked, auto off
    uw.set_prefs(True)
    monkeypatch.setattr(uw, "_last_busy", time.monotonic())
    _tick()
    assert server.should_exit is False                      # something just finished
    monkeypatch.setattr(uw, "_last_busy", time.monotonic() - uw.AUTO_QUIET_SECONDS - 1)
    _tick()
    assert server.should_exit is True


def test_unready_update_is_prepared_then_restarted():
    provider = _Provider(_info(ready=False))
    server = _setup(provider)
    uw.request_restart()
    _tick()
    assert provider.prepared == ["2.0"] and server.should_exit is True


def test_failed_prepare_is_reported_and_not_retried():
    provider = _Provider(_info(ready=False), prepare_ok=False)
    server = _setup(provider)
    uw.request_restart()
    _tick()
    _tick()
    assert provider.prepared == ["2.0"] and server.should_exit is False
    assert uw.status()["prepare_failed"] is True


def test_auto_restart_pref_survives_a_restart():
    uw.set_prefs(True)
    uw._reset_for_tests()                                   # what a new process sees
    assert uw.get_prefs() == {"auto_restart": True}


def test_same_environment_fallback_sees_files_replaced_in_place(monkeypatch):
    import importlib.metadata as md
    from app.utils import install_lock
    versions = {"ziya": "1.0"}

    def fake_version(dist):
        if dist not in versions:
            raise md.PackageNotFoundError(dist)
        return versions[dist]

    monkeypatch.setattr(md, "version", fake_version)
    _setup(_Provider(None))
    uw._providers()                                         # startup snapshot
    assert uw.find_update() == (None, None)
    versions["ziya"] = "1.1"
    _, info = uw.find_update()
    assert (info.running_version, info.installed_version) == ("1.0", "1.1")
    assert info.exec_path == sys.executable and info.argv == install_lock.reexec_argv()


def test_a_broken_provider_does_not_hide_the_next_one():
    from app.plugins import register_update_provider

    class Broken(_Provider):
        priority = 50

        def check(self):
            raise RuntimeError("boom")

    register_update_provider(Broken())
    good = _Provider(_info())
    register_update_provider(good)
    provider, info = uw.find_update()
    assert provider is good and info.installed_version == "2.0"


def test_routes_drive_the_watcher():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.update_routes import router
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    s = client.get("/api/update/status").json()
    assert s["boot_id"] == uw.BOOT_ID and s["update"] is None and s["can_restart"] is False
    assert client.post("/api/update/restart", json={}).json()["restart_requested"] is True
    assert client.post("/api/update/restart", json={"cancel": True}).json()["restart_requested"] is False
    assert client.put("/api/update/prefs", json={"auto_restart": True}).json()["auto_restart"] is True


def test_start_server_execs_only_after_uvicorn_returns():
    import app.main as m
    src = inspect.getsource(m.start_server)
    assert "uvicorn.run(" not in src
    run = src.index("server.run()")
    assert src.index("update_watch.set_server(server)") < run
    # The call start_server makes itself comes after uvicorn returns.
    assert run < src.rindex("update_watch.exec_if_pending()")
    # The only other call is in the exit deadline's hook, which runs once
    # serve() has returned (app/utils/exit_deadline.py), never after Ctrl-C.
    early = src[:run]
    assert early.count("update_watch.exec_if_pending()") == 1
    hook = early[early.index("def _restart_unless_interrupted"):
                 early.index("exit_deadline.arm_after_serve(")]
    assert "update_watch.exec_if_pending()" in hook


def test_ctrl_c_exits_quietly_and_never_restarts():
    # uvicorn re-raises SIGINT after its graceful shutdown.  start_server must
    # swallow it (no traceback) and return before exec_if_pending, so a queued
    # restart cannot bring back a server the user just stopped.
    import ast
    import textwrap
    import app.main as m
    tree = ast.parse(textwrap.dedent(inspect.getsource(m.start_server)))
    guarded = [t for t in ast.walk(tree) if isinstance(t, ast.Try)
               and any(ast.unparse(s) == "server.run()" for s in t.body)]
    assert guarded, "server.run() is not inside its own try block"
    handlers = [h for h in guarded[0].handlers if ast.unparse(h.type) == "KeyboardInterrupt"]
    assert handlers, "KeyboardInterrupt from server.run() is not handled"
    assert any(isinstance(s, ast.Return) for s in handlers[0].body)
    assert not any("exec_if_pending" in ast.unparse(s) for s in handlers[0].body)


def test_lifespan_starts_the_watcher_only_for_start_server():
    src = (Path(uw.__file__).parents[1] / "server.py").read_text()
    assert "_update_watch.server_attached()" in src and "_update_watch.run_forever()" in src


# -- busy items say where to find the work (2026-11-20) -----------------------
# The chip listed "A Task Card run" with nothing to click, so the user could
# not find the run a restart would stop.

def test_a_live_run_is_listed_with_its_card_project_and_conversation():
    from app.agents import live_runs, run_driver

    record = SimpleNamespace(source_conversation_id="conv-9")
    launch = run_driver.RunLaunch(
        run_id="run-7", root=None, project_id="proj-1", project_root=None,
        card=SimpleNamespace(id="card-3", name="Nightly report"),
        run_storage=SimpleNamespace(get=lambda run_id: record))

    async def listed():
        async def idle(_launch):
            await asyncio.sleep(30)
        orig, run_driver.drive_run = run_driver.drive_run, idle
        try:
            task = run_driver.start_run(launch)      # the real registration seam
            try:
                return uw.status()["busy"]
            finally:
                task.cancel()
                live_runs.unregister("run-7")
        finally:
            run_driver.drive_run = orig

    assert asyncio.run(listed()) == [{
        "kind": "task_run", "id": "run-7", "label": "Nightly report",
        "project_id": "proj-1", "card_id": "card-3", "conversation_id": "conv-9"}]
    assert live_runs.run_meta("run-7") == {}          # dropped with the run


def test_a_scheduled_run_has_no_conversation_key():
    from app.agents import live_runs, run_driver
    launch = run_driver.RunLaunch(
        run_id="run-8", root=None, project_id="proj-1", project_root=None,
        card=SimpleNamespace(id="card-3", name="Nightly report"),
        run_storage=SimpleNamespace(
            get=lambda run_id: SimpleNamespace(source_conversation_id=None)))
    meta = run_driver._run_meta(launch)

    async def listed():
        task = asyncio.create_task(asyncio.sleep(30))
        live_runs.register("run-8", task, meta)
        try:
            return uw.busy_items()
        finally:
            task.cancel()
            live_runs.unregister("run-8")

    assert asyncio.run(listed()) == [{
        "kind": "task_run", "id": "run-8", "label": "Nightly report",
        "project_id": "proj-1", "card_id": "card-3"}]


def test_a_run_record_that_cannot_be_read_still_lists_the_card():
    from app.agents import run_driver

    def boom(run_id):
        raise OSError("unreadable")
    launch = run_driver.RunLaunch(
        run_id="run-9", root=None, project_id="proj-1", project_root=None,
        card=SimpleNamespace(id="card-3", name="N"),
        run_storage=SimpleNamespace(get=boom))
    assert run_driver._run_meta(launch) == {
        "project_id": "proj-1", "card_id": "card-3", "card_name": "N"}


def test_a_delegate_plan_is_listed_with_its_conversation(monkeypatch):
    from app.agents import delegate_manager
    plans = {
        "plan-1": SimpleNamespace(name="Migrate", source_conversation_id="conv-src",
                                  orchestrator_id="conv-orch"),
        "plan-2": SimpleNamespace(name="Sweep", source_conversation_id=None,
                                  orchestrator_id="conv-orch-2"),
    }
    mgr = SimpleNamespace(project_id="proj-2", _plans=plans,
                          _running={"plan-1": {"d1"}, "plan-2": {"d2"}})
    monkeypatch.setattr(delegate_manager, "_instances", {"proj-2": mgr})
    assert uw.busy_items() == [
        {"kind": "delegates", "id": "plan-1", "label": "Migrate",
         "project_id": "proj-2", "conversation_id": "conv-src"},
        {"kind": "delegates", "id": "plan-2", "label": "Sweep",
         "project_id": "proj-2", "conversation_id": "conv-orch-2"},
    ]


# -- the routes run in worker threads (2026-12-03) ----------------------------
# They were coroutines that awaited nothing, kept on the event loop because
# _kick set an asyncio.Event directly.  status() reads package metadata from
# disk on every poll while no update is waiting, and the prefs route writes a
# file; both now run in Starlette's threadpool.

def test_update_routes_run_in_worker_threads(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routes.update_routes import router
    seen = []
    real_status = uw.status

    def status():
        try:
            asyncio.get_running_loop()
            seen.append("event loop")
        except RuntimeError:                                # no loop: a worker thread
            seen.append("worker")
        return real_status()

    monkeypatch.setattr(uw, "status", status)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    assert client.get("/api/update/status").status_code == 200
    assert client.post("/api/update/restart", json={}).status_code == 200
    assert client.put("/api/update/prefs", json={"auto_restart": True}).status_code == 200
    assert seen == ["worker"] * 3                           # every route, none on the loop


def test_a_restart_requested_from_a_worker_thread_wakes_the_watcher():
    # asyncio.Event.set() from another thread leaves the waiter asleep until
    # its own timeout: the chip's Restart would take up to a poll interval.
    server = _setup(_Provider(_info()))

    async def main():
        watcher = asyncio.create_task(uw.run_forever())
        await asyncio.sleep(0.05)                           # parked in its first 10 s sleep
        assert not watcher.done()
        started = time.monotonic()

        def from_a_worker():
            time.sleep(0.2)                                 # the loop is idle in select() by now
            uw.request_restart()

        threading.Thread(target=from_a_worker).start()
        await asyncio.wait_for(watcher, timeout=5)
        return time.monotonic() - started

    elapsed = asyncio.run(main())
    assert server.should_exit is True
    assert elapsed < 2, f"the watcher took {elapsed:.1f}s to notice the request"


def test_concurrent_pref_writes_do_not_collide():
    import json
    errors = []

    def writer(value):
        try:
            for _ in range(200):
                uw.set_prefs(value)
        except Exception as e:  # noqa: BLE001 -- reported below
            errors.append(repr(e))

    threads = [threading.Thread(target=writer, args=(i % 2 == 0,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    stored = json.loads(uw._prefs_path().read_text(encoding="utf-8"))
    assert stored in ({"auto_restart": True}, {"auto_restart": False})


# -- a turn that only waits for Apply does not hold a restart (2026-12-03) ----
# A queued restart sat behind four chat turns whose responses were long
# finished: each was parked in the diff-apply hold, the oldest for 41 hours.

def _sse(payload):
    import json
    return f"data: {json.dumps(payload)}\n\n"


def _diff_wait_frame(state, remaining=("a.py", "b.py")):
    """The frame app/server.py makes from the executor's diff_wait chunk."""
    from app.utils import apply_ledger
    chip = apply_ledger.chip_view({
        "expected": [{"path": "a.py"}, {"path": "b.py"}],
        "outcomes": [{"remaining": 1} for _ in remaining],
        "remaining": list(remaining),
    })
    chunk = {"type": "diff_wait", "state": state}
    if state == "done":
        chunk["outcome"] = "complete"
    return _sse({**chunk, "segment_id": "seg-1", **chip})


class _LiveTurn:
    """A turn running in the real relay; the test feeds it frames."""

    def __init__(self, monkeypatch, conversation_id="conv-1"):
        from app.agents import chat_turn_relay as relay
        monkeypatch.setattr(relay, "_lock", asyncio.Lock())
        self.relay, self.cid, self.frames = relay, conversation_id, asyncio.Queue()

    async def start(self):
        async def source():
            while True:
                frame = await self.frames.get()
                if frame is None:
                    return
                yield frame
        await self.relay.start_turn(self.cid, source())
        self.turn = self.relay._turns[self.cid]
        return self

    async def send(self, frame):
        seen = self.turn.last_frame_at
        await self.frames.put(frame)
        for _ in range(200):
            await asyncio.sleep(0.005)
            if self.frames.empty() and self.turn.last_frame_at != seen:
                return
        raise AssertionError("the relay did not publish the frame")

    async def end(self):
        await self.frames.put(None)
        await self.turn.task


def test_a_turn_waiting_for_apply_does_not_hold_a_requested_restart(monkeypatch):
    server = _setup(_Provider(_info()))

    async def scenario():
        turn = await _LiveTurn(monkeypatch).start()
        await turn.send(_sse({"content": "Here is the change."}))
        uw.request_restart()
        await uw.tick()
        writing = (server.should_exit, uw.status()["busy"])
        await turn.send(_diff_wait_frame("waiting"))
        parked = (uw.status()["busy"], turn.relay.active_conversation_ids())
        await uw.tick()
        restarting = server.should_exit
        await turn.end()
        return writing, parked, restarting

    writing, parked, restarting = asyncio.run(scenario())
    assert writing == (False, [{"kind": "chat", "id": "conv-1"}])   # control: a response holds it
    # Not listed, but still a running turn to chat_spawn / chat_post.
    assert parked == ([], ["conv-1"])
    assert restarting is True


def test_the_model_going_on_after_the_applies_holds_the_restart_again(monkeypatch):
    server = _setup(_Provider(_info()))

    async def scenario():
        turn = await _LiveTurn(monkeypatch).start()
        await turn.send(_diff_wait_frame("waiting"))
        parked = uw.status()["busy"]
        await turn.send(_diff_wait_frame("waiting", remaining=("b.py",)))
        one_applied = uw.status()["busy"]
        await turn.send(_diff_wait_frame("done", remaining=()))
        uw.request_restart()
        await uw.tick()
        resumed = (server.should_exit, uw.status()["busy"])
        await turn.end()
        return parked, one_applied, resumed

    parked, one_applied, resumed = asyncio.run(scenario())
    assert parked == [] and one_applied == []
    assert resumed == (False, [{"kind": "chat", "id": "conv-1"}])


def test_a_response_that_mentions_diff_wait_is_not_a_hold(monkeypatch):
    _setup(_Provider(_info()))

    async def scenario():
        turn = await _LiveTurn(monkeypatch).start()
        await turn.send(_sse({"content": 'the frame is {"type": "diff_wait", "state": "waiting"}'}))
        busy = uw.status()["busy"]
        await turn.end()
        return busy

    assert asyncio.run(scenario()) == [{"kind": "chat", "id": "conv-1"}]


def test_auto_restart_counts_an_apply_as_activity(monkeypatch):
    server = _setup(_Provider(_info()))
    uw.set_prefs(True)
    long_ago = uw.AUTO_QUIET_SECONDS + 1

    async def scenario():
        turn = await _LiveTurn(monkeypatch).start()
        await turn.send(_diff_wait_frame("waiting"))
        monkeypatch.setattr(uw, "_last_busy", time.monotonic() - long_ago)
        await uw.tick()
        just_applied = server.should_exit
        turn.turn.apply_wait_at = time.time() - long_ago
        monkeypatch.setattr(uw, "_last_busy", time.monotonic() - long_ago)
        await uw.tick()
        left_alone = server.should_exit
        await turn.end()
        return just_applied, left_alone

    just_applied, left_alone = asyncio.run(scenario())
    assert just_applied is False      # someone is clicking Apply: not between two clicks
    assert left_alone is True


def test_the_executor_announces_the_hold_in_frames_the_relay_reads():
    app_dir = Path(uw.__file__).parents[1]
    executor = (app_dir / "streaming_tool_executor.py").read_text()
    assert "'type': 'diff_wait', 'state': 'waiting'" in executor
    assert "'type': 'diff_wait', 'state': 'done'" in executor
    # app/server.py forwards the chunk whole, so those keys are the frame's.
    assert "chunk.get('type') == 'diff_wait'" in (app_dir / "server.py").read_text()
