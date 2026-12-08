"""
Process exit is bounded once the server has finished (app/utils/exit_deadline.py).

Reported 2026-12-05: Ctrl-C with two turns streaming printed "Finished
server process" and then hung in ``concurrent.futures.thread._python_exit``
until two more Ctrl-C.  A pool worker inside a blocking read cannot be
interrupted, the interpreter joins every such worker before it exits, and
``asyncio.run`` waits for any task that holds on through cancellation.

The end-to-end tests run a real process (and, for the seam, a real uvicorn
server stopped with a real SIGINT), because the thing under test is whether
the process goes away.  Each has a control without the deadline that must
still be running, so the test cannot pass on a process that exits anyway.
"""
import inspect
import os
import re
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from app.utils import exit_deadline

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")


def _spawn(script: str, *args: str) -> subprocess.Popen:
    env = dict(os.environ, PYTHONUNBUFFERED="1")
    env["PYTHONPATH"] = os.pathsep.join(
        [p for p in (env.get("PYTHONPATH"), str(REPO)) if p])
    return subprocess.Popen(
        [sys.executable, "-c", textwrap.dedent(script), *args],
        cwd=str(REPO), env=env, text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT)


def _finish(proc: subprocess.Popen, within: float):
    """(exit code or None if still running after ``within`` s, output)."""
    try:
        out, _ = proc.communicate(timeout=within)
        return proc.returncode, out
    except subprocess.TimeoutExpired:
        proc.kill()
        out, _ = proc.communicate()
        return None, out


# ── a blocked pool worker no longer holds the process ───────────────────

BLOCKED_WORKER = """
    import atexit, sys, threading, time
    from concurrent.futures import ThreadPoolExecutor
    from app.utils import exit_deadline

    atexit.register(lambda: print("EXIT_HANDLER_RAN", flush=True))
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="stuck-reader")
    pool.submit(threading.Event().wait)          # never returns
    pool.submit(lambda: None)                    # leaves an idle worker
    time.sleep(0.3)
    if sys.argv[1] == "armed":
        exit_deadline.arm(lambda: 4, grace=0.5)
    print("MAIN_RETURNED", flush=True)
"""


def test_blocked_pool_worker_does_not_hold_the_process():
    code, out = _finish(_spawn(BLOCKED_WORKER, "armed"), within=15)
    assert "MAIN_RETURNED" in out
    assert code == 4, out                        # the code the caller asked for
    assert "EXIT_HANDLER_RAN" in out             # exit handlers still ran
    report = next(l for l in out.splitlines() if "exiting now" in l)
    assert "stuck-reader_0" in report            # the blocked worker is named
    assert "stuck-reader_1" not in report        # the idle one is not
    assert "main thread at" in report and "_python_exit" in report


def test_control_without_the_deadline_the_process_is_still_running():
    code, out = _finish(_spawn(BLOCKED_WORKER, "unarmed"), within=3)
    assert "MAIN_RETURNED" in out                # main did return ...
    assert code is None                          # ... and the process stayed
    assert "exiting now" not in out


def test_a_process_that_exits_in_time_is_left_alone():
    code, out = _finish(_spawn("""
        import sys
        from app.utils import exit_deadline
        exit_deadline.arm(lambda: 4, grace=30)
        print("MAIN_RETURNED", flush=True)
        sys.exit(7)
    """), within=15)
    assert "MAIN_RETURNED" in out
    assert code == 7, out                        # its own code, not the deadline's
    assert "exiting now" not in out


# ── the seam: a real uvicorn server stopped with SIGINT ─────────────────

SERVER = """
    import asyncio, contextlib, sys, threading
    from concurrent.futures import ThreadPoolExecutor
    import uvicorn
    from starlette.applications import Starlette
    from app.utils import exit_deadline

    mode, armed = sys.argv[1], sys.argv[2] == "armed"
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stuck-reader")
    keep = []

    async def holds_through_cancellation():
        # What the Bedrock stream cleanup does: wait for a blocking close,
        # whatever is cancelled meanwhile.
        work = asyncio.get_running_loop().run_in_executor(pool, threading.Event().wait)
        while True:
            try:
                await asyncio.shield(work)
                return
            except asyncio.CancelledError:
                pass

    @contextlib.asynccontextmanager
    async def lifespan(app):
        if mode == "task":
            keep.append(asyncio.ensure_future(holds_through_cancellation()))
        else:
            pool.submit(threading.Event().wait)
        print("READY", flush=True)
        yield
        print("LIFESPAN_SHUTDOWN_DONE", flush=True)

    server = uvicorn.Server(uvicorn.Config(
        Starlette(lifespan=lifespan), host="127.0.0.1", port=0, log_level="info"))
    if armed:
        exit_deadline.arm_after_serve(server, lambda: 0 if server.started else 3, grace=0.5)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    print("RUN_RETURNED", flush=True)
"""


def _serve_and_interrupt(mode: str, armed: str, within: float):
    proc = _spawn(SERVER, mode, armed)
    lines = []
    for line in proc.stdout:
        lines.append(line)
        if "Uvicorn running on" in line:        # serving: signal handlers are in place
            break
    else:
        proc.kill()
        pytest.fail("server did not start:\n" + "".join(lines))
    proc.send_signal(signal.SIGINT)
    code, rest = _finish(proc, within)
    return code, "".join(lines) + rest


@pytest.mark.parametrize("mode", ["thread", "task"])
def test_ctrl_c_exits_a_server_with_work_that_cannot_be_stopped(mode):
    code, out = _serve_and_interrupt(mode, "armed", within=20)
    assert "LIFESPAN_SHUTDOWN_DONE" in out, out  # the graceful shutdown ran first
    assert "Finished server process" in out
    assert code == 0, out
    report = next(l for l in out.splitlines() if "exiting now" in l)
    assert "stuck-reader_0" in report
    if mode == "task":
        # asyncio.run never returned: the deadline was armed inside it.
        assert "RUN_RETURNED" not in out
        assert "_cancel_all_tasks" in report


@pytest.mark.parametrize("mode", ["thread", "task"])
def test_control_the_same_server_without_the_deadline_hangs(mode):
    code, out = _serve_and_interrupt(mode, "unarmed", within=4)
    assert "Finished server process" in out, out
    assert code is None, out


def test_start_server_arms_the_deadline_on_the_server_it_runs():
    import app.main as main
    src = inspect.getsource(main.start_server)
    arm = src.index("exit_deadline.arm_after_serve(")
    run = src.index("server.run()")
    assert src.index("server = uvicorn.Server(") < arm < run
    call = src[arm:run]
    assert re.match(r"exit_deadline\.arm_after_serve\(\s*server\b", call)
    # When serve() returns, the turns still running are handed over to be
    # resumed after the restart (tests/test_shutdown_resume.py).
    assert "on_return=_halt_running_turns" in call
    halt = src[src.index("def _halt_running_turns"):src.index("def _before_forced_exit")]
    assert "chat_turn_relay.halt_for_shutdown()" in halt
    # When the deadline passes, what the unfinished turns produced is saved
    # first.  A pending restart is still carried out, except after Ctrl-C,
    # which never restarts.
    assert "before_exit=_before_forced_exit" in call
    forced = src[src.index("def _before_forced_exit"):arm]
    assert "chat_turn_relay.flush_unfinished_sync" in forced
    assert "server_turn.flush_writers_sync" in forced
    assert forced.index("flush()") < forced.index("_restart_unless_interrupted()")
    hook = src[src.index("def _restart_unless_interrupted"):src.index("def _halt_running_turns")]
    assert "_captured_signals" in hook and "update_watch.exec_if_pending()" in hook


# ── on_return: the one place every stop passes ───────────────────────────

STOPPING = """
    import asyncio, contextlib, os, signal, sys, threading, time, urllib.request
    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import StreamingResponse
    from starlette.routing import Route
    from app.utils import exit_deadline

    sigints = int(sys.argv[1])
    keep = []

    async def turn():                            # a chat turn still running
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            print("TURN_CANCELLED", flush=True)
            raise

    async def stream(request):                   # a browser attached to it
        async def gen():
            while True:
                yield b"data: x\\n\\n"
                await asyncio.sleep(0.1)
        return StreamingResponse(gen(), media_type="text/event-stream")

    @contextlib.asynccontextmanager
    async def lifespan(app):
        keep.append(asyncio.ensure_future(turn()))
        yield
        print("LIFESPAN_SHUTDOWN", flush=True)

    server = uvicorn.Server(uvicorn.Config(
        Starlette(routes=[Route("/s", stream)], lifespan=lifespan),
        host="127.0.0.1", port=0, log_level="info"))

    def on_return():
        asyncio.get_running_loop()               # raises unless on the loop
        print("ON_RETURN main_thread=%s turn_running=%s" % (
            threading.current_thread() is threading.main_thread(),
            not keep[0].done()), flush=True)

    def client():
        while not server.started:
            time.sleep(0.05)
        port = server.servers[0].sockets[0].getsockname()[1]
        response = urllib.request.urlopen("http://127.0.0.1:%d/s" % port)
        response.read(8)
        for _ in range(sigints):
            os.kill(os.getpid(), signal.SIGINT)
            time.sleep(1.0)
        response.close()

    threading.Thread(target=client, daemon=True).start()
    exit_deadline.arm_after_serve(server, lambda: 0, on_return=on_return, grace=60)
    try:
        server.run()
    except KeyboardInterrupt:
        pass
    print("RUN_RETURNED", flush=True)
"""


@pytest.mark.parametrize("sigints", [1, 2])
def test_on_return_runs_on_the_loop_before_the_running_turns_are_cancelled(sigints):
    code, out = _finish(_spawn(STOPPING, str(sigints)), within=30)
    assert code == 0 and "RUN_RETURNED" in out, out
    # One Ctrl-C waits for the attached browser and then runs the lifespan
    # shutdown.  A second one skips it: on_return is all that still runs.
    assert ("LIFESPAN_SHUTDOWN" in out) is (sigints == 1), out
    assert "ON_RETURN main_thread=True turn_running=True" in out, out
    assert out.index("ON_RETURN") < out.index("TURN_CANCELLED")


def test_an_on_return_that_raises_does_not_stop_the_exit():
    code, out = _finish(_spawn("""
        import asyncio
        from app.utils import exit_deadline

        class Server:
            async def serve(self):
                return "served"

        def boom():
            raise RuntimeError("hook failed")

        server = Server()
        exit_deadline.arm_after_serve(server, lambda: 0, on_return=boom, grace=60)
        print("SERVE", asyncio.run(server.serve()), flush=True)
    """), within=15)
    assert code == 0 and "SERVE served" in out, out


# ── arm(): order, exit code, single deadline ─────────────────────────────

@pytest.fixture
def fresh():
    exit_deadline._reset_for_tests()
    yield
    exit_deadline._reset_for_tests()


def test_before_exit_then_cleanup_then_exit_with_the_code_read_late(fresh):
    calls, done = [], threading.Event()
    code = {"value": 1}

    def exit_fn(c):
        calls.append(("exit", c))
        done.set()

    watcher = exit_deadline.arm(
        lambda: code["value"], grace=0.2,
        before_exit=lambda: calls.append("before_exit"),
        cleanup=lambda: calls.append("cleanup"), exit_fn=exit_fn)
    again = exit_deadline.arm(lambda: 99, grace=0.0, exit_fn=exit_fn)
    assert again is watcher                      # one deadline per process
    assert watcher.daemon and calls == []        # nothing before the grace ends
    code["value"] = 5                            # read when the deadline passes
    assert done.wait(5)
    watcher.join(5)
    assert calls == ["before_exit", "cleanup", ("exit", 5)]


def test_a_failing_cleanup_still_exits(fresh):
    calls, done = [], threading.Event()

    def boom():
        raise RuntimeError("exit handler failed")

    exit_deadline.arm(lambda: 2, grace=0.05, cleanup=boom,
                      exit_fn=lambda c: (calls.append(c), done.set()))
    assert done.wait(5)
    assert calls == [2]


def test_a_cleanup_that_blocks_is_cut_off(fresh, monkeypatch):
    monkeypatch.setattr(exit_deadline, "CLEANUP_SECONDS", 0.2)
    calls, done, release = [], threading.Event(), threading.Event()
    exit_deadline.arm(lambda: 6, grace=0.05, cleanup=lambda: release.wait(30),
                      exit_fn=lambda c: (calls.append(c), done.set()))
    started = time.monotonic()
    try:
        assert done.wait(5)
        assert time.monotonic() - started < 5
        assert calls == [6]
    finally:
        release.set()


def test_waiting_on_names_busy_threads_and_skips_idle_and_daemon_ones():
    from concurrent.futures import ThreadPoolExecutor
    release = threading.Event()
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="probe-pool")
    daemon = threading.Thread(target=release.wait, name="probe-daemon", daemon=True)
    try:
        pool.submit(lambda: None).result(5)      # an idle worker
        pool.submit(release.wait)                # a busy one
        daemon.start()
        time.sleep(0.2)
        report = "; ".join(exit_deadline.waiting_on())
        busy = [l for l in exit_deadline.waiting_on() if l.startswith("probe-pool")]
        assert len(busy) == 1 and " wait" in busy[0]
        assert "probe-daemon" not in report
    finally:
        release.set()
        pool.shutdown(wait=True)
