"""CPU time used by each thread of this process, keyed by ``native_id``.

For the stall report (app/utils/stall_watchdog.py).  The report's stacks are
one sample taken after the stall, and its process CPU figure says how much
was burned, not by whom: of 119 reports from one machine (December 2026),
about fifteen showed 20 or more CPU-seconds in a window with the event loop
idle or in a cheap call and no thread in CPU-bound code at the sample.  Two
readings of this table, one at each end of the window, name the threads.

``thread_cpu_times()`` returns ``{native_id: seconds}``, user plus system,
and ``{}`` where it cannot be read.  It never raises.

macOS: ``task_threads`` and ``thread_info``, through ``ctypes.PyDLL`` so the
GIL is kept for the whole reading (the calls do not block; releasing it
around each of several hundred would put the reader in the convoy it is
there to describe).  Thread ports are counted references, so a thread that
exits during the reading is not a hazard.  Linux: ``/proc/self/task``.
"""
from __future__ import annotations

import ctypes
import os
import sys
from typing import Dict

_THREAD_BASIC_INFO = 3
_THREAD_BASIC_INFO_COUNT = 10        # struct thread_basic_info, in ints
_THREAD_IDENTIFIER_INFO = 4
_THREAD_IDENTIFIER_INFO_COUNT = 6    # struct thread_identifier_info, in ints

_mach = None


def _mach_lib():
    global _mach
    if _mach is None:
        lib = ctypes.PyDLL(None)
        port, count = ctypes.c_uint, ctypes.c_uint
        lib.task_threads.argtypes = [port, ctypes.POINTER(ctypes.POINTER(port)),
                                     ctypes.POINTER(count)]
        lib.task_threads.restype = ctypes.c_int
        lib.thread_info.argtypes = [port, ctypes.c_int, ctypes.c_void_p, ctypes.POINTER(count)]
        lib.thread_info.restype = ctypes.c_int
        lib.mach_port_deallocate.argtypes = [port, port]
        lib.mach_port_deallocate.restype = ctypes.c_int
        lib.vm_deallocate.argtypes = [port, ctypes.c_size_t, ctypes.c_size_t]
        lib.vm_deallocate.restype = ctypes.c_int
        _mach = (lib, ctypes.c_uint.in_dll(lib, "mach_task_self_").value)
    return _mach


def _darwin() -> Dict[int, float]:
    lib, task = _mach_lib()
    threads = ctypes.POINTER(ctypes.c_uint)()
    n = ctypes.c_uint(0)
    if lib.task_threads(task, ctypes.byref(threads), ctypes.byref(n)) != 0:
        return {}
    out: Dict[int, float] = {}
    basic = (ctypes.c_int * _THREAD_BASIC_INFO_COUNT)()
    ident = (ctypes.c_uint64 * 3)()
    try:
        for i in range(n.value):
            port = threads[i]
            try:
                c = ctypes.c_uint(_THREAD_IDENTIFIER_INFO_COUNT)
                if lib.thread_info(port, _THREAD_IDENTIFIER_INFO, ident, ctypes.byref(c)) != 0:
                    continue        # the thread ended
                c = ctypes.c_uint(_THREAD_BASIC_INFO_COUNT)
                if lib.thread_info(port, _THREAD_BASIC_INFO, basic, ctypes.byref(c)) != 0:
                    continue
                # user_time and system_time, each (seconds, microseconds).
                out[int(ident[0])] = (basic[0] + basic[2]) + (basic[1] + basic[3]) / 1e6
            finally:
                lib.mach_port_deallocate(task, port)
    finally:
        lib.vm_deallocate(task, ctypes.cast(threads, ctypes.c_void_p).value or 0,
                          n.value * ctypes.sizeof(ctypes.c_uint))
    return out


def _linux() -> Dict[int, float]:
    tick = float(os.sysconf("SC_CLK_TCK"))
    out: Dict[int, float] = {}
    for entry in os.scandir("/proc/self/task"):
        try:
            with open(f"/proc/self/task/{entry.name}/stat", "rb") as f:
                # The command name is in parentheses and may hold spaces.
                fields = f.read().rsplit(b")", 1)[1].split()
            out[int(entry.name)] = (int(fields[11]) + int(fields[12])) / tick   # utime, stime
        except (OSError, ValueError, IndexError):
            continue                # the thread ended
    return out


def thread_cpu_times() -> Dict[int, float]:
    try:
        if sys.platform == "darwin":
            return _darwin()
        if sys.platform.startswith("linux"):
            return _linux()
    except Exception:  # noqa: BLE001 -- a diagnostic never breaks its caller
        pass
    return {}


def busiest(before: Dict[int, float], after: Dict[int, float], names: Dict[int, str],
            top: int = 8, floor_s: float = 0.05) -> str:
    """One line naming the threads that used the most CPU between two
    readings; '' when there is nothing to say."""
    if not before or not after:
        return ""
    used = sorted(((cpu - before.get(tid, 0.0), tid) for tid, cpu in after.items()),
                  reverse=True)
    parts = [f"{names.get(tid) or f'(native thread {tid})'} {secs:.1f}s"
             for secs, tid in used[:top] if secs >= floor_s]
    if not parts:
        return ""
    rest = sum(secs for secs, _tid in used[top:] if secs > 0)
    tail = f"; {len(used) - top} other threads {rest:.1f}s" if len(used) > top and rest >= floor_s else ""
    return ", ".join(parts) + tail
