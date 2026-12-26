"""``ziya-jobwrap``: the process a managed job runs under (design/job-runner.md).

Stdlib only.  Started by ``JobManager`` in its own session, so it survives
the server that launched it; the server holds no pipes to it and learns
everything from the files it writes in the job directory:

  journal.jsonl   output records in the shadow journal format
                  ({"t": "cmd"|"output"|"exit"|"meta", "seq", "ts", ...}),
                  so ``app.utils.journal_wait`` serves jobs unchanged
  status.json     written once, on exit: code or signal, duration

Usage: ``ziya-jobwrap --job-dir DIR --cwd DIR [--max-runtime S] -- COMMAND``

The command is run with ``sh -c`` in a NEW session (its own process
group), and the wrapper itself is the group leader's parent.  Killing the
job means ``killpg`` on the child's pid, which the wrapper records in
``status.json`` as ``pgid`` immediately after spawn so the manager can do
it even if the wrapper has since died.  At ``--max-runtime`` the wrapper
sends TERM to the group, then KILL after a grace period, and records
``reason: max_runtime``.

Output is read line by line from a merged stdout+stderr pipe and appended
as ``output`` records of at most OUTPUT_CHUNK_BYTES; the journal rotates
at ROTATION_CAP_BYTES, and output past TOTAL_CAP_BYTES is counted, not
stored.  Journaling writes are plaintext: the job directory is server-only
(write-policy ``SERVER_ONLY_PATHS``) and a job's output is the user's own
command output, like a shell tool result.
"""
from __future__ import annotations

import argparse
import json
import os
try:
    import resource
except ImportError:  # Windows: no resource module; peak RSS stays None
    resource = None
import signal
import subprocess
import sys
import threading
import time
from typing import Optional

OUTPUT_CHUNK_BYTES = 64 * 1024
ROTATION_CAP_BYTES = 50 * 1024 * 1024
TOTAL_CAP_BYTES = 200 * 1024 * 1024
KILL_GRACE_S = 10.0
# After the command exits: how long to keep reading output a descendant
# may still be holding the pipe for.
DRAIN_GRACE_S = 2.0
_KILL_SIGNAL = getattr(signal, "SIGKILL", signal.SIGTERM)


def _ts() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _load_redactor():
    """app/shadow/redaction.py's Redactor, loaded by file path: this wrapper
    runs with the standard library only and ``app`` may not be importable.
    That module imports nothing from ``app`` at its top level.  None when it
    cannot be loaded; the journal is then written as before."""
    try:
        import importlib.util
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "shadow", "redaction.py")
        spec = importlib.util.spec_from_file_location("_ziya_job_redaction", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.Redactor()
    except Exception:  # noqa: BLE001
        return None


class _Journal:
    """Append-only JSONL with the shadow record shape and size rotation.

    Credentials in the command and its output are redacted (strict form, see
    app/shadow/redaction.py): the journal is what ``job_read`` hands the
    model.  One redactor per journal, so a private key split across output
    chunks is removed whole."""

    def __init__(self, job_dir: str):
        self.job_dir = job_dir
        self.path = os.path.join(job_dir, "journal.jsonl")
        self._seq = 0
        self._lock = threading.Lock()
        self._bytes = 0
        self._total_bytes = 0
        self._dropped_bytes = 0
        self._rotations = 0
        open(self.path, "a").close()
        os.chmod(self.path, 0o600)
        self._redactor = _load_redactor()

    def _redact(self, text: str) -> str:
        if self._redactor is None:
            return text
        try:
            return self._redactor.redact(text, strict=True)
        except Exception:  # noqa: BLE001 -- never lose output to the redactor
            return text

    def append(self, rec: dict) -> int:
        with self._lock:
            self._seq += 1
            rec["seq"] = self._seq
            rec["ts"] = _ts()
            line = json.dumps(rec, ensure_ascii=False) + "\n"
            n = len(line.encode("utf-8", errors="replace"))
            self._total_bytes += n
            if self._total_bytes > TOTAL_CAP_BYTES:
                # Past the hard cap: count, don't store.  seq still advances
                # so a waiter sees "change"; the text is a placeholder.
                self._dropped_bytes += n
                return self._seq
            if self._bytes + n > ROTATION_CAP_BYTES and self._bytes > 0:
                self._rotations += 1
                os.replace(self.path, os.path.join(self.job_dir, f"journal.{self._rotations}.jsonl"))
                self._bytes = 0
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(line)
            self._bytes += n
            return self._seq

    def cmd(self, text: str) -> int:
        return self.append({"t": "cmd", "text": self._redact(text)})

    def output(self, text: str, cmd_seq: int, stream: str = "stdout") -> None:
        data = self._redact(text).encode("utf-8", errors="replace")
        for i in range(0, len(data), OUTPUT_CHUNK_BYTES):
            chunk = data[i:i + OUTPUT_CHUNK_BYTES]
            self.append({"t": "output", "cmd_seq": cmd_seq, "stream": stream,
                         "text": chunk.decode("utf-8", errors="replace"),
                         "truncated": (i + OUTPUT_CHUNK_BYTES) < len(data)})

    def exit(self, cmd_seq: int, code, **extra) -> int:
        return self.append({"t": "exit", "cmd_seq": cmd_seq, "code": code, **extra})

    def meta(self, event: str, data: dict) -> int:
        return self.append({"t": "meta", "event": event, "data": data})

    @property
    def dropped_bytes(self) -> int:
        return self._dropped_bytes


def _write_status(job_dir: str, status: dict) -> None:
    tmp = os.path.join(job_dir, "status.json.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(status, f, indent=1, sort_keys=True)
    os.chmod(tmp, 0o600)
    os.replace(tmp, os.path.join(job_dir, "status.json"))


def _git_sh() -> Optional[str]:
    """Git for Windows' ``sh.exe`` from the common install roots, or None."""
    roots = [os.environ.get("ProgramFiles", ""), os.environ.get("ProgramFiles(x86)", ""),
             os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")]
    for root in roots:
        if not root:
            continue
        candidate = os.path.join(root, "Git", "usr", "bin", "sh.exe")
        if os.path.isfile(candidate):
            return candidate
    return None


def _killpg(pgid: int, sig: int) -> None:
    if sys.platform == "win32":
        # No process groups on Windows; the recorded pgid is the child's
        # pid. Console jobs have no WM_CLOSE handler, so terminate their
        # tree directly. Windows has no SIGKILL or POSIX TERM grace period.
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(pgid)],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
        return
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def run(job_dir: str, cwd: str, command: str, max_runtime_s: float) -> int:
    journal = _Journal(job_dir)
    started = time.time()
    t0 = time.monotonic()
    cmd_seq = journal.cmd(command)
    argv = ["sh", "-c", command]
    creationflags = 0
    if sys.platform == "win32":
        # Windows has no sh; Git for Windows ships one.  The shell tool
        # puts its usr\bin on ITS children's PATH, but the wrapper is
        # stdlib-only and resolves on its own.  Without a window: the job
        # is background and its output is journalled, not shown.
        import shutil
        sh = shutil.which("sh") or _git_sh()
        if sh is None:
            duration = round(time.monotonic() - t0, 3)
            journal.exit(cmd_seq, 127, signal=None, duration_s=duration,
                         reason="spawn_failed")
            _write_status(job_dir, {
                "state": "exited", "wrapper_pid": os.getpid(), "pgid": 0,
                "started_at": started, "ended_at": time.time(),
                "exit_code": 127, "signal": None, "duration_s": duration,
                "peak_rss_bytes": None, "reason": "spawn_failed",
                "output_dropped_bytes": 0,
            })
            return 0
        argv = [sh, "-c", command]
        creationflags = subprocess.CREATE_NO_WINDOW
    proc = subprocess.Popen(
        argv,
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        cwd=cwd, start_new_session=True, creationflags=creationflags,
    )
    # On POSIX the child leads a fresh session, so its pid is the pgid the
    # manager signals; on Windows it is simply the tree root taskkill /T
    # starts from.
    pgid = proc.pid
    # Record the group id before anything else: the manager needs it to
    # kill the job even if this wrapper is gone.
    _write_status(job_dir, {"state": "running", "wrapper_pid": os.getpid(), "pgid": pgid,
                            "started_at": started})

    reason = {"value": None}

    def _terminate(why: str, sig_first: int = signal.SIGTERM) -> None:
        if reason["value"] is None:
            reason["value"] = why
        journal.meta("kill", {"reason": why, "signal": sig_first})
        _killpg(pgid, sig_first)
        deadline = time.monotonic() + KILL_GRACE_S
        while proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if proc.poll() is None:
            _killpg(pgid, _KILL_SIGNAL)

    # The manager's job_kill signals THIS wrapper with TERM; relay to the
    # group so the whole tree goes, not just us.
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(
        target=_terminate, args=("killed",), daemon=True).start())
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    watchdog = None
    if max_runtime_s and max_runtime_s > 0:
        watchdog = threading.Timer(max_runtime_s, _terminate, args=("max_runtime",))
        watchdog.daemon = True
        watchdog.start()

    assert proc.stdout is not None
    # Output is read on a thread so the job ends when its COMMAND does.  A
    # process the command left behind (a daemon, an ssh control master)
    # inherits the pipe and can hold it open long after.  Reading to
    # end-of-file kept such a job "running", and counted against the job
    # limits, until max_runtime -- or without end once that process had left
    # the group, where the max_runtime kill does not reach it.
    gate = threading.Lock()
    detached = threading.Event()

    def _pump() -> None:
        for raw in proc.stdout:
            with gate:
                if detached.is_set():
                    return
                journal.output(raw.decode("utf-8", errors="replace"), cmd_seq)

    reader = threading.Thread(target=_pump, name="jobwrap-output", daemon=True)
    reader.start()
    code = proc.wait()
    reader.join(DRAIN_GRACE_S)
    if reader.is_alive():
        with gate:
            detached.set()
        journal.meta("output_detached", {
            "reason": "the command exited; a process it started still holds its output"})
    if watchdog is not None:
        watchdog.cancel()

    duration = time.monotonic() - t0
    try:
        peak_rss = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
        if sys.platform != "darwin":
            peak_rss *= 1024  # Linux reports KiB; macOS bytes
    except Exception:  # noqa: BLE001
        peak_rss = None
    sig = -code if code < 0 else None
    status = {
        "state": "exited", "wrapper_pid": os.getpid(), "pgid": pgid,
        "started_at": started, "ended_at": time.time(),
        "exit_code": code if code >= 0 else None, "signal": sig,
        "duration_s": round(duration, 3), "peak_rss_bytes": peak_rss,
        "reason": reason["value"] or "exit",
        "output_dropped_bytes": journal.dropped_bytes,
    }
    journal.exit(cmd_seq, status["exit_code"], signal=sig, duration_s=status["duration_s"],
                 reason=status["reason"])
    _write_status(job_dir, status)
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="ziya-jobwrap", add_help=True)
    ap.add_argument("--job-dir", required=True)
    ap.add_argument("--cwd", required=True)
    ap.add_argument("--max-runtime", type=float, default=0.0)
    ap.add_argument("command", nargs=argparse.REMAINDER)
    ns = ap.parse_args(argv)
    cmd = ns.command
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if len(cmd) != 1:
        ap.error("exactly one command string after --")
    return run(ns.job_dir, ns.cwd, cmd[0], ns.max_runtime)


if __name__ == "__main__":
    sys.exit(main())
