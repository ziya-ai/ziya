"""
Notice a newer installed Ziya and restart into it when nothing is running.

Reported 2026-11-11: an upgrade left a running server on the old version,
and the first sign of it was a failed response.  The toolbox launcher now
keeps each version's venv where toolbox does not delete it, and pip/pipx
upgrades no longer replace files under a running ziya
(app/utils/install_lock.py), so the old server keeps working.  Nothing
told the user a newer version was waiting, though; that is this module.

``tick`` asks the registered UpdateProviders (app/plugins) whether a newer
version is installed, falling back to this environment's installed
distribution version, and prepares it (``UpdateProvider.prepare``) so the
restart itself is quick.  The header chip reads ``status`` through
/api/update/* (app/routes/update_routes.py).

A restart happens only when nothing runs in this process -- no chat turn,
no Task Card run, no delegate plan -- and either the user asked for one, or
auto-restart is on and nothing has run for AUTO_QUIET_SECONDS.  The
exception is a forced request ("Restart now" beside the list of running
work, reported missing 2026-12-12): it restarts as soon as the new version
is ready and stops that work as Ctrl-C does.  Running chat turns are
recorded as interrupted and the server-started ones resume after the
restart (chat_turn_relay.halt_for_shutdown); Task Card runs are reconciled
to "held" at the next start and resume from the block they stopped in
(TaskRunStorage.reconcile_stale_runs); delegate plans are saved by the
lifespan shutdown.

Either way the restart is a graceful uvicorn shutdown (lifespan shutdown
runs: MCP servers stop,
delegate state is saved) followed by ``exec_if_pending`` in
app.main.start_server once ``Server.run`` returns, so the exec happens on
the main thread with the listening socket closed.  The new process binds
the same port; tabs see ``boot_id`` change.

Managed jobs (``job_start``) are not counted: they run in their own
session and the exec does not stop them.

A chat turn parked in a diff-apply hold (design/await-diff-apply.md) is not
counted either.  Its response is finished and saved; it waits for someone to
click Apply, which can be days, and reported 2026-12-03 a queued restart sat
behind four such turns, the oldest 41 hours old.  A restart ends the hold:
the diffs stay applicable, but the model does not go on by itself after the
last apply, and applies made in the hold before the restart are not reported
to the next turn (the apply ledger is in memory).  So that an
automatic restart does not land between two Apply clicks, the start of a
hold and each apply in it count as activity for AUTO_QUIET_SECONDS.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from app.utils.logging_utils import logger

POLL_SECONDS = 60.0
FAST_POLL_SECONDS = 3.0
AUTO_QUIET_SECONDS = 120.0
SHUTDOWN_GRACE_SECONDS = 5
#: Seconds from the start of a restart to the exec, whatever the shutdown is
#: still waiting for.  Reported 2026-12-13: the lifespan shutdown hung after
#: the chat turns were stopped (the MCP shutdown has no bound), so uvicorn's
#: serve() never returned and nothing that runs after it -- the exec here,
#: app/utils/exit_deadline.py -- ever ran.  The listening socket was already
#: closed, so the server took no requests while Task Card runs and jobs went
#: on, until it was killed.  A normal restart reaches the exec in seconds.
RESTART_DEADLINE_SECONDS = 45.0
_PREFS_FILE = "update_prefs.json"
# Set by start_server for its own process after its checks; the restarted
# process must run those checks again rather than inherit "done".
_PROCESS_MARKERS = ("ZIYA_AUTH_CHECKED", "ZIYA_PARENT_AUTH_COMPLETE", "ZIYA_SKIP_INIT")

#: Different on every start; a tab compares it to tell a restart happened.
BOOT_ID = uuid.uuid4().hex

_server: Any = None              # uvicorn.Server, from start_server
_pending: Any = None             # UpdateInfo to exec once the server stops
_info: Any = None
_provider: Any = None
_fallback: Any = None
_preparing = False
_prepare_failed: Optional[str] = None
#: Set once the server is stopping (stop_preparing): no prepare starts after.
_stopping = False
_restart_requested = False
#: Asked for with force: restart without waiting for busy_items().
_restart_forced = False
_last_busy = time.monotonic()
_prefs: Optional[Dict[str, bool]] = None
_wake: Optional[asyncio.Event] = None
_loop: Optional[asyncio.AbstractEventLoop] = None   # the loop _wake belongs to
# The routes run in worker threads; two prefs writers share one temp file.
_prefs_lock = threading.Lock()


class _SameEnvironmentProvider:
    """pip / pipx / editable installs: this environment's files were replaced
    in place, so the installed distribution version no longer matches the
    one this process started with.  The restart is the same interpreter and
    command line, which then loads the new files."""

    provider_id = "same-environment"
    _DISTS = ("amzn-ziya", "ziya")

    def __init__(self) -> None:
        self._started = self._versions()

    def _versions(self) -> Dict[str, str]:
        from importlib.metadata import PackageNotFoundError, version
        out: Dict[str, str] = {}
        for dist in self._DISTS:
            try:
                out[dist] = str(version(dist))
            except PackageNotFoundError:
                pass
        return out

    def check(self):
        from app.plugins.interfaces import UpdateInfo
        from app.utils import install_lock
        now = self._versions()
        for dist in self._DISTS:
            was, is_ = self._started.get(dist), now.get(dist)
            if was and is_ and is_ != was:
                return UpdateInfo(installed_version=is_, running_version=was,
                                  exec_path=sys.executable,
                                  argv=install_lock.reexec_argv())
        return None

    def prepare(self, info) -> bool:
        return True


# -- preferences --------------------------------------------------------------

def _prefs_path():
    from app.utils.paths import get_ziya_home
    return get_ziya_home() / _PREFS_FILE


def get_prefs() -> Dict[str, bool]:
    global _prefs
    if _prefs is None:
        try:
            raw = json.loads(_prefs_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        if not isinstance(raw, dict):
            raw = {}
        _prefs = {"auto_restart": bool(raw.get("auto_restart", False))}
    return dict(_prefs)


def set_prefs(auto_restart: bool) -> Dict[str, bool]:
    global _prefs
    prefs = {"auto_restart": bool(auto_restart)}
    path = _prefs_path()
    tmp = path.with_name(path.name + ".tmp")
    with _prefs_lock:
        _prefs = prefs
        tmp.write_text(json.dumps(prefs), encoding="utf-8")
        os.replace(tmp, path)
    _kick()
    return dict(prefs)


# -- what is running ----------------------------------------------------------

def busy_items() -> List[Dict[str, str]]:
    """Work a restart would stop: running chat turns, Task Card runs and
    delegate plans in this process.  A turn that only waits for its diffs
    to be applied is not listed (see the module docstring)."""
    items: List[Dict[str, str]] = []
    try:
        from app.agents.chat_turn_relay import restart_blocking_conversation_ids
        items += [{"kind": "chat", "id": c} for c in restart_blocking_conversation_ids()]
    except (ImportError, AttributeError) as e:
        logger.debug(f"update watch: chat turns: {e!r}")
    try:
        from app.agents import live_runs
        for r in live_runs.live_run_ids():
            meta = live_runs.run_meta(r)
            items.append(_located(
                {"kind": "task_run", "id": r},
                label=meta.get("card_name"), project_id=meta.get("project_id"),
                card_id=meta.get("card_id"),
                conversation_id=meta.get("conversation_id")))
    except (ImportError, AttributeError) as e:
        logger.debug(f"update watch: task runs: {e!r}")
    try:
        # Same private read as the lifespan shutdown's delegate persistence.
        from app.agents import delegate_manager as _dm
        for mgr in list(_dm._instances.values()):
            for plan_id, running in list(mgr._running.items()):
                if not running:
                    continue
                plan = (getattr(mgr, "_plans", None) or {}).get(plan_id)
                items.append(_located(
                    {"kind": "delegates", "id": plan_id},
                    label=getattr(plan, "name", None),
                    project_id=getattr(mgr, "project_id", None),
                    conversation_id=(getattr(plan, "source_conversation_id", None)
                                     or getattr(plan, "orchestrator_id", None))))
    except (ImportError, AttributeError) as e:
        logger.debug(f"update watch: delegates: {e!r}")
    return items


def _last_apply_activity() -> Optional[float]:
    """``time.monotonic()`` of the latest start of, or apply in, a diff-apply
    hold that is still waiting; None when no turn is in one."""
    try:
        from app.agents.chat_turn_relay import apply_wait_idle_seconds
        idle = apply_wait_idle_seconds()
    except (ImportError, AttributeError) as e:
        logger.debug(f"update watch: apply waits: {e!r}")
        return None
    return None if idle is None else time.monotonic() - idle


def _located(item: Dict[str, str], **where: Optional[str]) -> Dict[str, str]:
    """``item`` plus whatever is known about where the user can find it:
    label, project_id, card_id, conversation_id.  Unknown keys are left
    out, so the chip links only what it can open."""
    item.update({k: str(v) for k, v in where.items() if v})
    return item


# -- finding an update --------------------------------------------------------

def _providers() -> List[Any]:
    global _fallback
    try:
        from app.plugins import get_update_providers
        registered = get_update_providers()
    except ImportError:
        registered = []
    if _fallback is None:
        _fallback = _SameEnvironmentProvider()
    return registered + [_fallback]


def find_update() -> Tuple[Any, Any]:
    """(provider, UpdateInfo) from the first provider that reports one."""
    for provider in _providers():
        try:
            info = provider.check()
        except Exception as e:  # noqa: BLE001 -- one broken provider must not hide the rest
            logger.debug(f"update provider {getattr(provider, 'provider_id', '?')}: {e!r}")
            continue
        if info is not None:
            return provider, info
    return None, None


def _running_version() -> Optional[str]:
    try:
        from app.utils import version_util
        return str(version_util.get_current_version())
    except Exception:  # noqa: BLE001 -- display only
        return None


def status() -> Dict[str, Any]:
    info = _info
    return {
        "boot_id": BOOT_ID,
        "running_version": info.running_version if info is not None else _running_version(),
        "update": None if info is None else {
            "version": info.installed_version,
            "ready": bool(info.ready),
            "notes_url": info.notes_url,
        },
        "preparing": _preparing,
        "prepare_failed": info is not None and _prepare_failed == info.installed_version,
        "busy": busy_items(),
        "restart_requested": _restart_requested,
        "restart_forced": _restart_forced,
        "restarting": _pending is not None,
        "auto_restart": get_prefs()["auto_restart"],
        "can_restart": _server is not None,
    }


# -- restarting ---------------------------------------------------------------

def set_server(server: Any) -> None:
    global _server
    _server = server


def server_attached() -> bool:
    return _server is not None


def request_restart(force: bool = False) -> None:
    """Restart once nothing is running.  With ``force``, as soon as the new
    version is ready, stopping what is (see the module docstring).  A plain
    request does not take back an earlier forced one."""
    global _restart_requested, _restart_forced
    _restart_requested = True
    _restart_forced = _restart_forced or bool(force)
    _kick()


def cancel_restart() -> None:
    global _restart_requested, _restart_forced
    _restart_requested = False
    _restart_forced = False


def _kick() -> None:
    """Wake the watcher.  Callers are route handlers running in worker
    threads, and asyncio.Event.set() is only safe on the loop's own thread:
    set from another thread it leaves the watcher asleep until its timeout."""
    wake, loop = _wake, _loop
    if wake is None or loop is None:
        return
    try:
        loop.call_soon_threadsafe(wake.set)
    except RuntimeError:
        pass  # the loop has closed: the server is shutting down


def _due(busy: List[Dict[str, str]]) -> bool:
    info = _info
    if info is None or not info.ready or _pending is not None or _server is None:
        return False
    if _restart_forced:
        return True
    if busy:
        return False
    if _restart_requested:
        return True
    return get_prefs()["auto_restart"] and time.monotonic() - _last_busy >= AUTO_QUIET_SECONDS


def _begin_restart(info: Any, busy: Optional[List[Dict[str, str]]] = None) -> None:
    global _pending
    _pending = info
    if busy:
        logger.info(f"🔄 Restarting into ziya {info.installed_version} without waiting, as asked: "
                    f"stopping {len(busy)} running item(s)")
    else:
        logger.info(f"🔄 Restarting into ziya {info.installed_version}: nothing is running")
    _server.config.timeout_graceful_shutdown = SHUTDOWN_GRACE_SECONDS
    _server.should_exit = True
    _arm_restart_deadline(info)


def _arm_restart_deadline(info: Any) -> None:
    """Exec into the new version RESTART_DEADLINE_SECONDS from now if the
    process is still here.  It is the first deadline exit_deadline holds, so
    it also bounds the wait after serve() returns (app.main.start_server)."""
    from app.utils import exit_deadline
    exit_deadline.arm(lambda: 1, grace=RESTART_DEADLINE_SECONDS,
                      before_exit=_exec_at_deadline,
                      reason=f"after the restart into ziya {info.installed_version} began")


def _exec_at_deadline() -> None:
    """The restart's deadline passed: save what the unfinished turns have
    produced (their closing saves will not run now) and exec.  A Ctrl-C
    during the restart means stop, as in app.main.start_server."""
    server = _server
    if server is not None and getattr(server, "_captured_signals", None):
        return
    try:
        from app.agents import chat_turn_relay
        from app.utils import server_turn
        flushes = (chat_turn_relay.flush_unfinished_sync, server_turn.flush_writers_sync)
    except Exception:  # noqa: BLE001 -- the exec goes on
        flushes = ()
    for flush in flushes:
        try:
            flush()
        except Exception:  # noqa: BLE001
            pass
    exec_if_pending()


def exec_if_pending() -> None:
    """Called by start_server after uvicorn returns.  Replaces this process
    with the new version when a restart was begun; otherwise returns."""
    info = _pending
    if info is None:
        return
    env = dict(os.environ)
    env.update(info.env)
    for key in _PROCESS_MARKERS:
        env.pop(key, None)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:  # noqa: BLE001
            pass
    try:
        os.execve(info.exec_path, info.argv, env)
    except OSError as e:
        logger.error(f"Could not restart into ziya {info.installed_version} ({e}); "
                     f"start ziya again to use it.")


# -- the loop -----------------------------------------------------------------

async def tick() -> None:
    """One poll: refresh what is installed, prepare it, restart if due."""
    global _info, _provider, _preparing, _prepare_failed, _restart_requested, _last_busy
    global _restart_forced
    if _pending is not None:
        return
    _provider, _info = await asyncio.to_thread(find_update)
    if _info is None:
        _restart_requested = False
        _restart_forced = False
        return
    if not _info.ready and not _preparing and not _stopping \
            and _prepare_failed != _info.installed_version:
        version = _info.installed_version
        _preparing = True
        try:
            ok = await asyncio.to_thread(_provider.prepare, _info)
        except Exception as e:  # noqa: BLE001 -- a provider bug must not stop the watcher
            logger.warning(f"Preparing ziya {version} failed: {e}")
            ok = False
        finally:
            _preparing = False
        if ok:
            _provider, _info = await asyncio.to_thread(find_update)
        if not ok or (_info is not None and not _info.ready):
            _prepare_failed = version
            return
        if _info is None:
            return
        logger.info(f"🔄 ziya {version} is ready to restart into")
    busy = busy_items()
    if busy:
        _last_busy = time.monotonic()
    else:
        applied = _last_apply_activity()
        if applied is not None:
            _last_busy = max(_last_busy, applied)
    if _due(busy):
        _begin_restart(_info, busy)


def stop_preparing() -> None:
    """The server is stopping: stop a prepare that is still running.

    Reported 2026-12-21: Ctrl-C while the toolbox provider was building the
    next version's venv.  The launcher it runs is in its own session, so the
    signal never reached it; the server exited, the launcher died of SIGPIPE
    on its next progress line, and its pip went on installing alone.  The
    user's next ``ziya`` found the lock's holder dead, took the half-built
    venv for a broken one and ran ``rm -rf`` on it under pip ("Directory not
    empty"), and every start after that failed the same way.

    Called from app.main.start_server when uvicorn returns, the one place
    every stop passes.  ``UpdateProvider.stop_prepare`` must not block.
    """
    global _stopping
    _stopping = True
    provider, info = _provider, _info
    if not _preparing or provider is None:
        return
    stop = getattr(provider, "stop_prepare", None)
    if stop is None:
        return
    version = getattr(info, "installed_version", "?")
    try:
        stop()
        logger.info(f"Stopped preparing ziya {version}: the server is stopping. "
                    "It is set up again on the next start.")
    except Exception as e:  # noqa: BLE001 -- nothing may stop the exit
        logger.warning(f"Could not stop preparing ziya {version}: {e!r}")


def _interval() -> float:
    if _info is not None and (_restart_requested or get_prefs()["auto_restart"]):
        return FAST_POLL_SECONDS
    return POLL_SECONDS


async def _sleep(seconds: float) -> None:
    if _wake is None:
        await asyncio.sleep(seconds)
        return
    try:
        await asyncio.wait_for(_wake.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass
    _wake.clear()


async def run_forever() -> None:
    """Background loop, started from the server lifespan."""
    global _wake, _loop
    _loop = asyncio.get_running_loop()
    _wake = asyncio.Event()
    _providers()  # snapshot the versions this server started with
    await _sleep(10.0)
    while _pending is None:
        try:
            await tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.debug(f"update watch: {e!r}")
        if _pending is None:
            await _sleep(_interval())


def _reset_for_tests() -> None:
    global _server, _pending, _info, _provider, _fallback, _preparing
    global _prepare_failed, _restart_requested, _restart_forced, _last_busy, _prefs, _wake, _loop
    global _stopping
    _server = _pending = _info = _provider = _fallback = None
    _preparing = False
    _prepare_failed = None
    _stopping = False
    _restart_requested = False
    _restart_forced = False
    _last_busy = time.monotonic()
    _prefs = None
    _wake = None
    _loop = None
