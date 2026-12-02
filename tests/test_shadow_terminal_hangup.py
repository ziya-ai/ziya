"""A shadow host must end when its terminal does.

Reported 2026-11-29: sessions outlived the window that ran them.  Closing
the window gives the host EOF on stdin and a SIGHUP; it passed one SIGHUP
to the child and then waited for the child to close the PTY.  A child that
did not exit on that SIGHUP kept the host for ever, in one of two states:

* silent child: stdin stayed in the select set reading EOF, so the loop
  spun at 100% CPU re-sending SIGHUP;
* printing child: the write to the dead terminal raised EIO, ``run`` left
  through its ``finally`` and blocked in ``waitpid``.

Both left the registry entry, socket and journal behind, so the session
still showed in ``shadow_list``.

Outermost surface: a real host process on a real PTY whose master is closed.
"""
import os
import pty
import select
import signal
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="POSIX pty only")

HOST = ("from app.shadow.pty_host import run_interactive; import sys; "
        "sys.exit(run_interactive({argv!r}, label='hangup'))")

# Bounded so a child the host rightly leaves behind ends on its own.
SILENT = "trap '' HUP; i=0; while [ $i -lt 20 ]; do sleep 1; i=$((i+1)); done"
CHATTY = "trap '' HUP; i=0; while [ $i -lt 100 ]; do echo x; sleep 0.2; i=$((i+1)); done"


def _read_until(fd, needle: bytes, timeout=15.0) -> bytes:
    buf = b""
    deadline = time.time() + timeout
    while time.time() < deadline and needle not in buf:
        r, _, _ = select.select([fd], [], [], 0.2)
        if fd in r:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
    return buf


def _start(tmp_path, argv):
    env = dict(os.environ, HOME=str(tmp_path), PYTHONPATH=os.getcwd(), TERM="xterm")
    pid, fd = pty.fork()
    if pid == 0:
        os.execvpe(sys.executable, [sys.executable, "-c", HOST.format(argv=argv)], env)
    out = _read_until(fd, b"C-x C-z for menu")
    assert b"shadow session" in out, out
    return pid, fd


def _wait_exit(pid, timeout):
    """Seconds the host took to exit, or None if it is still running."""
    t0 = time.time()
    while time.time() - t0 < timeout:
        done, _ = os.waitpid(pid, os.WNOHANG)
        if done:
            return time.time() - t0
        time.sleep(0.05)
    return None


def _sessions(tmp_path):
    d = tmp_path / ".ziya" / "shadow" / "sessions"
    return sorted(p.name for p in d.iterdir()) if d.exists() else []


def _close_window_and_expect_exit(tmp_path, argv):
    pid, fd = _start(tmp_path, argv)
    try:
        # The session is registered while the window is open: the "nothing
        # left behind" assertion below is not passing on an empty directory.
        assert any(n.endswith(".json") for n in _sessions(tmp_path))
        time.sleep(0.5)
        os.close(fd)
        took = _wait_exit(pid, timeout=10.0)
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass
    assert took is not None, "host still running 10 s after its terminal closed"
    assert _sessions(tmp_path) == []
    return took


def test_child_that_exits_on_hangup_ends_the_session_at_once(tmp_path):
    assert _close_window_and_expect_exit(tmp_path, ["sh", "-i"]) < 2.0


def test_silent_child_that_ignores_hangup_does_not_keep_the_host(tmp_path):
    _close_window_and_expect_exit(tmp_path, ["sh", "-c", SILENT])


def test_printing_child_that_ignores_hangup_does_not_keep_the_host(tmp_path):
    _close_window_and_expect_exit(tmp_path, ["sh", "-c", CHATTY])


def test_sigterm_to_the_host_ends_it_even_if_the_child_ignores_hangup(tmp_path):
    pid, fd = _start(tmp_path, ["sh", "-c", SILENT])
    try:
        time.sleep(0.5)          # let the child install its trap first
        os.kill(pid, signal.SIGTERM)
        took = _wait_exit(pid, timeout=10.0)
    finally:
        try:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        except (ProcessLookupError, ChildProcessError):
            pass
        os.close(fd)
    assert took is not None, "host still running 10 s after SIGTERM"
    assert _sessions(tmp_path) == []


def test_host_does_not_spin_while_waiting_out_the_grace_period(tmp_path):
    """Between EOF on stdin and the end of the grace period the loop must
    idle on its tick, not busy-poll the closed descriptor."""
    import resource
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    _close_window_and_expect_exit(tmp_path, ["sh", "-c", SILENT])
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    cpu = (after.ru_utime + after.ru_stime) - (before.ru_utime + before.ru_stime)
    from app.shadow.pty_host import HANGUP_GRACE_S
    # Start-up imports cost a few hundred ms; a spin would add ~HANGUP_GRACE_S.
    assert cpu < 0.6 * HANGUP_GRACE_S + 0.6, f"host used {cpu:.2f}s CPU"
